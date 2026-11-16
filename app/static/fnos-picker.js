import {TrimApp} from './vendor/trim-web-app-0.6.0.js';

let sdk;

export async function pickFolders() {
  sdk ||= new TrimApp();
  await sdk.ready();
  if (sdk.isStandaloneWeb) {
    throw new Error('请从飞牛桌面打开“音乐去重”，再选择文件夹；已授权目录仍可在下方浏览。');
  }
  const result = await sdk.pickSharedFile({
    title: '选择音乐文件夹', okText: '选择并授权', creatable: false,
    sidebarGroup: ['myFiles', 'otherShare', 'favorites', 'external', 'storage'],
  });
  if (result === undefined) return [];
  if (result.code !== 0) throw new Error(result.msg || '飞牛未能完成目录授权，请重试。');
  if (!Array.isArray(result.data) || result.data.some(path => typeof path !== 'string')) {
    throw new Error('飞牛返回的目录格式不正确，请重新选择。');
  }
  return result.data;
}
