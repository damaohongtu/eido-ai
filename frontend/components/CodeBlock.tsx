import React, { useCallback, useEffect, useRef, useState } from 'react';
import { copyText } from '../utils/clipboard';

interface CodeBlockProps {
  children: React.ReactNode;
}

type CopyStatus = 'idle' | 'copied' | 'failed';

/**
 * Markdown 代码块：在原有 <pre> 上叠加一个复制按钮。
 *
 * 复制内容直接取 <pre> 的 textContent，避免解析 react-markdown 的
 * children 结构；对超长代码、流式输出中的半成品同样有效。
 */
const CodeBlock: React.FC<CodeBlockProps> = ({ children }) => {
  const preRef = useRef<HTMLPreElement | null>(null);
  const timerRef = useRef<number | null>(null);
  const [status, setStatus] = useState<CopyStatus>('idle');

  useEffect(
    () => () => {
      if (timerRef.current) window.clearTimeout(timerRef.current);
    },
    [],
  );

  const handleCopy = useCallback(async (event: React.MouseEvent) => {
    event.stopPropagation();
    const text = preRef.current?.textContent ?? '';
    const ok = await copyText(text);
    setStatus(ok ? 'copied' : 'failed');
    if (timerRef.current) window.clearTimeout(timerRef.current);
    timerRef.current = window.setTimeout(() => setStatus('idle'), 1600);
  }, []);

  const label =
    status === 'copied' ? '已复制' : status === 'failed' ? '复制失败' : '复制';

  return (
    <div className="code-block relative group">
      <button
        type="button"
        onClick={handleCopy}
        aria-label="复制代码"
        className={`code-copy-btn absolute right-2 top-2 z-10 rounded-md px-2 py-1 text-[11px] font-medium transition-colors ${
          status === 'copied'
            ? 'bg-emerald-600 text-white'
            : status === 'failed'
              ? 'bg-red-600 text-white'
              : 'bg-gray-700/85 text-gray-100 hover:bg-gray-600'
        }`}
      >
        {label}
      </button>
      <pre ref={preRef}>{children}</pre>
    </div>
  );
};

export default CodeBlock;
