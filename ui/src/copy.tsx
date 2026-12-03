// Reusable copy button and chat message bubble, shared across conversations and
// rendered Markdown code blocks.

import { useEffect, useRef, useState, type ReactNode } from "react";
import { copyText } from "./clipboard";
import { useT } from "./i18n";
import { Icon } from "./icons";

const COPIED_MS = 1800;

/** Button that copies ``text`` via ``copyText`` and briefly confirms with a check mark. */
export function CopyButton({
  text,
  className = "",
  showLabel = false,
  label,
}: {
  text: string;
  className?: string;
  showLabel?: boolean;
  label?: string;
}) {
  const t = useT();
  const [copied, setCopied] = useState(false);
  const timer = useRef<number | null>(null);
  useEffect(
    () => () => {
      if (timer.current !== null) window.clearTimeout(timer.current);
    },
    [],
  );
  const copyLabel = label ?? t("Copy");
  const textLabel = copied ? t("Copied") : copyLabel;
  const onCopy = () => {
    void copyText(text).then((ok) => {
      if (!ok) return;
      setCopied(true);
      if (timer.current !== null) window.clearTimeout(timer.current);
      timer.current = window.setTimeout(() => {
        setCopied(false);
        timer.current = null;
      }, COPIED_MS);
    });
  };
  return (
    <button
      type="button"
      className={`copy-btn${copied ? " copied" : ""}${className ? ` ${className}` : ""}`}
      title={textLabel}
      aria-label={textLabel}
      onClick={onCopy}
    >
      <Icon name={copied ? "check" : "copy"} size={13} />
      {showLabel && <span>{textLabel}</span>}
    </button>
  );
}

/** A conversation bubble whose author/agent label and copy control stay outside text
 *  selection while its body stays freely selectable and copyable as raw ``text``. */
export function MessageBubble({
  role,
  text,
  meta,
  children,
}: {
  role: "user" | "assistant";
  text: string;
  meta?: ReactNode;
  children: ReactNode;
}) {
  return (
    <div className={`bubble ${role}${meta ? " has-meta" : " no-meta"}`}>
      {meta ? (
        <div className="bubble-head">
          <span className="bubble-meta">{meta}</span>
          <CopyButton text={text} className="bubble-copy" />
        </div>
      ) : (
        <CopyButton text={text} className="bubble-copy bubble-copy-float" />
      )}
      <div className="bubble-body">{children}</div>
    </div>
  );
}
