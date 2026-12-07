/**
 * 复制文本到剪贴板。
 *
 * 优先使用 Clipboard API；在非安全上下文（如 http://内网IP）下
 * navigator.clipboard 不可用或会抛错，退回到 textarea + execCommand。
 */
export async function copyText(text: string): Promise<boolean> {
  if (!text) return false;
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // 继续尝试降级方案
  }
  // 降级：隐藏 textarea + execCommand。
  // showModal() 打开 <dialog> 后，弹窗外的 DOM 处于 inert 状态，部分浏览器
  // （Safari / iOS）会因此拒绝复制；所以优先挂到当前打开的 dialog 里。
  const host = document.querySelector('dialog[open]') ?? document.body;
  const textarea = document.createElement('textarea');
  textarea.value = text;
  textarea.setAttribute('readonly', '');
  textarea.style.position = 'fixed';
  textarea.style.top = '-9999px';
  textarea.style.opacity = '0';
  host.appendChild(textarea);
  try {
    textarea.focus();
    textarea.select();
    textarea.setSelectionRange(0, textarea.value.length);
    return document.execCommand('copy');
  } catch {
    return false;
  } finally {
    host.removeChild(textarea);
  }
}
