// Reading and posting reviews/comments in independent languages.
//
// Reviews and comment drafts are displayed in the reader's dashboard language by default
// (cached per action content hash on the server without altering the draft), while the
// language actually posted to GitHub is configured independently (defaulting to the
// repository's public language).

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";
import { api, type PostLanguageChoice, type UserLanguagePrefs } from "./api";
import { ErrorBox, Section, useAct } from "./components";
import { useMe } from "./data";
import { useLang, useT } from "./i18n";
import { Icon } from "./icons";
import { Skeleton, useToast } from "./ui";

export interface Translation {
  body: string;
  comments: string[];
  to: string;
  cached: boolean;
  unchanged?: boolean;
}

export const LANGUAGE_NAME: Record<string, string> = { en: "English", zh: "中文" };
export const LANGUAGE_CODE_LABEL: Record<string, string> = { en: "EN", zh: "中文" };

const FENCED_RE = /```[\s\S]*?```/g;
const INLINE_RE = /`[^`\n]+`/g;
const COMMENT_RE = /<!--[\s\S]*?-->/g;
const SUB_RE = /<sub>[\s\S]*?<\/sub>/gi;
const URL_RE = /https?:\/\/\S+/g;
const MD_LINK_RE = /\[[^\]]*\]\([^)]*\)/g;
const QUOTED_RE = /"[^"\n]{1,200}"|“[^”\n]{1,200}”|「[^」\n]{1,200}」/g;
const CJK_RE = /[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]/g;
const LETTER_RE = /[A-Za-z\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]/g;

/** Detect whether Markdown prose is primarily Chinese (``zh``) or English (``en``). */
export function detectTextLanguage(text: string): "en" | "zh" {
  let prose = (text || "")
    .replace(COMMENT_RE, " ")
    .replace(FENCED_RE, " ")
    .replace(INLINE_RE, " ")
    .replace(SUB_RE, " ")
    .replace(URL_RE, " ");
  const ownLines = prose.split("\n").filter((ln) => !ln.trimStart().startsWith(">"));
  const own = ownLines.join("\n").replace(MD_LINK_RE, " ").replace(QUOTED_RE, " ");
  const target = (own.match(LETTER_RE)?.length ?? 0) > 0 ? own : prose;
  const cjk = target.match(CJK_RE)?.length ?? 0;
  if (cjk === 0) return "en";
  const letters = target.match(LETTER_RE)?.length ?? 0;
  if (letters > 0 && cjk >= 8 && cjk / letters > 0.25) return "zh";
  for (const line of target.split("\n")) {
    const lc = line.match(CJK_RE)?.length ?? 0;
    if (lc < 4) continue;
    const ll = line.match(LETTER_RE)?.length ?? 0;
    if (!ll) continue;
    const ratio = lc / ll;
    if ((lc >= 4 && ratio > 0.5) || (lc >= 8 && ratio > 0.25)) return "zh";
  }
  return "en";
}

function quickHash(text: string): string {
  let h = 2166136261;
  for (let i = 0; i < text.length; i++) {
    h ^= text.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return (h >>> 0).toString(16);
}

export interface AutoTranslationState {
  needsTranslation: boolean;
  sourceLang: "en" | "zh";
  targetLang: "en" | "zh";
  showingTranslation: boolean;
  isTranslating: boolean;
  /** True while waiting for auto-translation before showing untranslated prose. */
  awaitingTranslation: boolean;
  translatedBody: string | null;
  translatedComments: string[] | null;
  showOriginal: boolean;
  setShowOriginal: (v: boolean) => void;
  requestTranslation: () => void;
  error: Error | null;
}

/** Auto-translate an action's review/comment prose into the user's dashboard language
 *  in-place by default (when enabled in the user's language preferences and the source
 *  language differs from the dashboard language). */
export function useAutoTranslateAction({
  actionId,
  body,
  comments = [],
  enabled,
}: {
  actionId: string;
  body: string;
  comments?: string[];
  enabled: boolean;
}): AutoTranslationState {
  const { lang } = useLang();
  const me = useMe().data;
  const autoDisplay = me?.language_prefs?.display_in_user_language !== false;
  const combined = useMemo(
    () => (comments.length ? `${body}\n\x1e\n${comments.join("\n\x1e\n")}` : body),
    [body, comments],
  );
  const sourceLang = useMemo(() => detectTextLanguage(combined), [combined]);
  const targetLang: "en" | "zh" = lang === "zh" ? "zh" : "en";
  const needsTranslation = Boolean(actionId && body.trim() && sourceLang !== targetLang);
  const contentSig = useMemo(() => quickHash(combined), [combined]);

  const [showOriginal, setShowOriginal] = useState(false);
  const [manualRequested, setManualRequested] = useState(false);

  // Reset per-item override when dashboard language or underlying action changes.
  useEffect(() => {
    setShowOriginal(false);
    setManualRequested(false);
  }, [actionId, targetLang, contentSig]);

  const shouldFetch = Boolean(enabled && needsTranslation && (autoDisplay || manualRequested));

  const q = useQuery({
    queryKey: ["action-translation", actionId, targetLang, contentSig],
    queryFn: () => api.post<Translation>(`/api/actions/${actionId}/translate`, { to: targetLang }),
    enabled: shouldFetch,
    staleTime: Infinity,
    gcTime: 30 * 60_000,
    retry: 1,
  });

  const data = q.data && q.data.to === targetLang && !q.data.unchanged ? q.data : null;
  const showingTranslation = Boolean(data && !showOriginal && (autoDisplay || manualRequested));
  const isTranslating = Boolean(shouldFetch && (q.isLoading || q.isFetching) && !data);
  const awaitingTranslation = Boolean(isTranslating && !showOriginal && !q.error);

  return {
    needsTranslation,
    sourceLang,
    targetLang,
    showingTranslation,
    isTranslating,
    awaitingTranslation,
    translatedBody: data ? data.body : null,
    translatedComments: data ? data.comments : null,
    showOriginal,
    setShowOriginal,
    requestTranslation: () => {
      setShowOriginal(false);
      setManualRequested(true);
    },
    error: q.error instanceof Error ? q.error : q.error ? new Error(String(q.error)) : null,
  };
}

/** Compact inline status & toggle strip for translated reviews and comments. */
export function TranslationBar({
  tr,
  postLangNote,
}: {
  tr: AutoTranslationState;
  postLangNote?: string;
}) {
  const t = useT();
  if (!tr.needsTranslation && !postLangNote) return null;
  const srcName = LANGUAGE_CODE_LABEL[tr.sourceLang] ?? tr.sourceLang;
  const tgtName = LANGUAGE_NAME[tr.targetLang] ?? tr.targetLang;

  return (
    <div className="stack" style={{ gap: 4 }}>
      <div className="row small" style={{ gap: 8, flexWrap: "wrap", alignItems: "center" }}>
        {tr.isTranslating && (
          <>
            <span className="pill status-info">
              <Icon name="globe" size={12} />
              {`${t("Translating to")} ${tgtName}…`}
            </span>
            {!tr.showOriginal && (
              <button
                type="button"
                className="ghost sm"
                onClick={() => tr.setShowOriginal(true)}
              >
                {`${t("View original while waiting")} (${srcName})`}
              </button>
            )}
          </>
        )}
        {tr.showingTranslation && (
          <>
            <span className="pill status-info">
              <Icon name="globe" size={12} />
              {`${t("Shown in")} ${tgtName}`}
            </span>
            <button
              type="button"
              className="ghost sm"
              onClick={() => tr.setShowOriginal(true)}
            >
              {`${t("Show original")} (${srcName})`}
            </button>
          </>
        )}
        {tr.needsTranslation && !tr.showingTranslation && !tr.isTranslating && (
          <button
            type="button"
            className="ghost sm"
            onClick={() => tr.requestTranslation()}
          >
            <Icon name="globe" size={12} />
            {tr.translatedBody
              ? `${t("Show translation")} (${tgtName})`
              : `${t("Translate to")} ${tgtName}`}
          </button>
        )}
        {postLangNote && <span className="muted">{postLangNote}</span>}
      </div>
      {tr.error && <ErrorBox error={tr.error} />}
    </div>
  );
}

/** Calm placeholder shown while an uncached review is still being translated so
 *  untranslated prose does not flash and jump mid-read. */
export function TranslationPlaceholder({ tr }: { tr: AutoTranslationState }) {
  const t = useT();
  const tgtName = LANGUAGE_NAME[tr.targetLang] ?? tr.targetLang;
  return (
    <div className="stack" style={{ gap: 8, padding: "4px 0" }}>
      <span className="small muted">{`${t("Waiting for translation to")} ${tgtName}…`}</span>
      <Skeleton rows={4} />
    </div>
  );
}

/** Personal settings card for default review display language and independent GitHub posting language. */
export function LanguagePrefsCard() {
  const t = useT();
  const toast = useToast();
  const client = useQueryClient();
  const me = useMe();
  const prefs: UserLanguagePrefs = me.data?.language_prefs ?? {
    display_in_user_language: true,
    post_language: "repo",
  };
  const save = useAct(
    (next: UserLanguagePrefs) => api.put<UserLanguagePrefs>("/api/me/language-prefs", next),
    [["me"]],
  );

  const update = (patch: Partial<UserLanguagePrefs>) => {
    const next: UserLanguagePrefs = { ...prefs, ...patch };
    save.mutate(next, {
      onSuccess: () => {
        void client.invalidateQueries({ queryKey: ["me"] });
        toast({ title: t("Saved"), icon: "check" });
      },
    });
  };

  return (
    <Section
      title={t("Review & comment language")}
      hint={t(
        "Display review drafts and comments in your dashboard language by default while choosing the language posted to GitHub independently.",
      )}
    >
      <div className="stack" style={{ gap: 12 }}>
        <label className="row small" style={{ gap: 8, cursor: "pointer" }}>
          <input
            type="checkbox"
            checked={prefs.display_in_user_language}
            disabled={save.isPending}
            onChange={(e) => update({ display_in_user_language: e.target.checked })}
          />
          <span>{t("Display reviews & comments in my dashboard language by default")}</span>
        </label>
        <div className="row" style={{ gap: 10, flexWrap: "wrap", alignItems: "center" }}>
          <span className="small muted">{t("Default posting language")}:</span>
          <select
            value={prefs.post_language}
            disabled={save.isPending}
            aria-label={t("Default posting language")}
            onChange={(e) => update({ post_language: e.target.value as PostLanguageChoice })}
          >
            <option value="repo">{t("Repository public language (default)")}</option>
            <option value="en">English</option>
            <option value="zh">中文</option>
          </select>
          <span className="small muted">
            {t("You can also override the posting language on any individual draft before posting.")}
          </span>
        </div>
        <ErrorBox error={save.error} />
      </div>
    </Section>
  );
}
