import { setTimeout as pause } from 'node:timers/promises';

async function switchState(adb) {
  for (let attempt = 0; attempt < 10; attempt++) {
    const xml = adb('exec-out', 'uiautomator', 'dump', '/dev/stdout');
    const node = xml.match(/<node\b(?=[^>]*\bcheckable="true")[^>]*>/)?.[0];
    if (node && xml.includes('开发者模式')) return node.includes('checked="true"');
    await pause(150);
  }
  throw new Error('Developer mode switch not found');
}

export async function enableDeveloperMode(adb, tap, appId) {
  await tap('打开会话菜单');
  await tap('设置');
  const alreadyEnabled = await switchState(adb);
  if (!alreadyEnabled) await tap('开发者模式');
  await tap('完成');

  return async () => {
    if (alreadyEnabled) return;
    adb('shell', 'am', 'force-stop', appId);
    adb('shell', 'am', 'start', '-W', '-n', `${appId}/.MainActivity`);
    await tap('打开会话菜单');
    await tap('设置');
    if (await switchState(adb)) await tap('开发者模式');
    await tap('完成');
  };
}
