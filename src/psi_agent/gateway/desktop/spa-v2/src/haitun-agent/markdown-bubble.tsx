import { memo, useDeferredValue, useMemo } from "react";
import { DEFAULT_LANGUAGE, type Language } from "../i18n";
import { renderMd } from "../services/renderMd";

/**
 * Agent Markdown bubble. Must stay ``memo`` + ``useMemo`` + ``useDeferredValue``.
 *
 * FocusChatThread re-renders on every SSE delta (inline callbacks, no list
 * virtualization). memo skips settled history bubbles; useDeferredValue skips
 * intermediate values on the growing one so marked/hljs/KaTeX is not O(n^2)
 * on the main thread. Do not "optimize" this back to inline ``renderMd`` —
 * that is why the final answer used to freeze then jump in after thinking
 * had already streamed.
 */
export const MarkdownBubble = memo(function MarkdownBubble({
  text,
  language = DEFAULT_LANGUAGE,
}: {
  text: string;
  language?: Language;
}) {
  const deferredText = useDeferredValue(text);
  const html = useMemo(
    () => renderMd(deferredText, language),
    [deferredText, language],
  );
  return (
    <div
      className="focus-chat-bubble"
      dangerouslySetInnerHTML={{ __html: html }}
    />
  );
});
