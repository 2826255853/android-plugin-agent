package com.example.pluginhost

import android.content.Context
import android.os.Bundle
import org.json.JSONObject
import java.net.Proxy
import java.net.URL
import java.security.MessageDigest
import java.security.cert.CertificateException
import java.security.cert.X509Certificate
import java.util.UUID
import javax.net.ssl.HostnameVerifier
import javax.net.ssl.HttpsURLConnection
import javax.net.ssl.SSLContext
import javax.net.ssl.X509TrustManager

internal fun verifyCandidateDownload(context: Context, arguments: Bundle): String {
    val projectId = requireNotNull(arguments.getString("stageD3Project"))
    val deliveryId = requireNotNull(arguments.getString("stageD3Delivery"))
    val expectedHash = requireNotNull(arguments.getString("stageD3Hash"))
    val store = DesktopPairingStore(context)
    val pairing = checkNotNull(store.read())
    val credential = checkNotNull(pairing.credential)
    val endpoint = pairing.link.endpoint
    val scope = DeliveryProtocol.Scope(endpoint.fingerprint, store.device().id, credential.id, projectId)
    val tls = SSLContext.getInstance("TLSv1.3").apply {
        init(null, arrayOf(object : X509TrustManager {
            override fun checkServerTrusted(chain: Array<X509Certificate>, authType: String) {
                val leaf = chain.firstOrNull() ?: throw CertificateException("Missing server certificate")
                if (MessageProtocol.sha256Hex(leaf.encoded) != endpoint.fingerprint) {
                    throw CertificateException("Server certificate does not match the pairing")
                }
                leaf.checkValidity()
            }

            override fun checkClientTrusted(chain: Array<X509Certificate>, authType: String) {
                throw CertificateException("Unexpected client certificate")
            }

            override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
        }), null)
    }

    fun request(action: String) = JSONObject().put("deliveryVersion", 1).put("type", "delivery.$action")
        .put("requestId", UUID.randomUUID().toString()).put("projectId", projectId)

    fun <T> post(action: String, request: JSONObject, read: (HttpsURLConnection) -> T): T {
        val body = request.toString().toByteArray(Charsets.UTF_8)
        val connection = URL("${endpoint.address}/v1/delivery/$action").openConnection(Proxy.NO_PROXY) as HttpsURLConnection
        try {
            connection.sslSocketFactory = tls.socketFactory
            // The trust manager authenticates the paired certificate by its pinned fingerprint.
            connection.hostnameVerifier = HostnameVerifier { _, session ->
                MessageProtocol.sha256Hex(session.peerCertificates.first().encoded) == endpoint.fingerprint
            }
            connection.instanceFollowRedirects = false
            connection.connectTimeout = 5_000
            connection.readTimeout = 5_000
            connection.requestMethod = "POST"
            connection.doOutput = true
            connection.setFixedLengthStreamingMode(body.size)
            connection.setRequestProperty("Content-Type", "application/json")
            connection.setRequestProperty("Accept-Encoding", "identity")
            connection.setRequestProperty("Authorization", "Bearer ${credential.token}")
            connection.setRequestProperty("X-Credential-Id", credential.id)
            connection.outputStream.use { it.write(body) }
            return read(connection)
        } finally {
            connection.disconnect()
        }
    }

    fun readJson(connection: HttpsURLConnection): JSONObject {
        check(connection.responseCode == 200) { "Expected HTTP 200, received ${connection.responseCode}" }
        return DeliveryProtocol.parse(connection.inputStream.bufferedReader(Charsets.UTF_8).use { it.readText() })
    }

    val query = request("query").put("after", "").put("limit", 20)
    val page = post("query", query, ::readJson)
    DeliveryProtocol.checkPage(page, query, scope, System.currentTimeMillis() * 1_000)
    val listed = page.getJSONArray("receipts").getJSONObject(0)
    check(listed.getString("deliveryId") == deliveryId)
    val lookup = request("lookup").put("deliveryId", deliveryId)
    val found = post("lookup", lookup, ::readJson)
    DeliveryProtocol.checkSingleReceipt(found, lookup, scope, System.currentTimeMillis() * 1_000)
    val receipt = found.getJSONObject("receipt")
    check(receipt.toString() == listed.toString())
    check(receipt.getString("packageSha256") == expectedHash)

    val size = receipt.getInt("sizeBytes")
    val sha256 = MessageDigest.getInstance("SHA-256")
    var segments = 0
    for (offset in 0 until size step 512) {
        val length = minOf(512, size - offset)
        val download = request("download").put("deliveryId", deliveryId).put("packageSha256", expectedHash)
            .put("offset", offset).put("length", length)
        post("download", download) { response ->
            check(response.responseCode == 206) { "Expected HTTP 206, received ${response.responseCode}" }
            check(response.contentType == "application/octet-stream" && response.contentLength == length)
            check(response.getHeaderField("Content-Range") == "bytes $offset-${offset + length - 1}/$size")
            check(response.getHeaderField("ETag") == "\"$expectedHash\"")
            check(response.getHeaderField("X-Delivery-Id") == deliveryId)
            check(response.getHeaderField("X-Delivery-Request-Id") == download.getString("requestId"))
            check(response.contentEncoding == null && response.getHeaderField("Location") == null)
            val bytes = response.inputStream.use { it.readBytes() }
            check(bytes.size == length)
            sha256.update(bytes)
            segments++
        }
    }
    check(segments > 1 && sha256.digest().joinToString("") { "%02x".format(it) } == expectedHash)
    return "$segments segments, $size bytes, SHA-256 matched"
}
