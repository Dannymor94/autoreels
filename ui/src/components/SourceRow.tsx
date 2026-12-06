import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, type ProjectItem } from "../api/client";
import { L } from "../labels";
import {UiIcon} from "./UiIcon";

const STATUS_LABELS: Record<ProjectItem["status"], string> = {
  unprocessed: "Не обработан", draft: "Черновик", empty: "Нет подходящих роликов",
  failed: "Ошибка обработки", ready: "Есть ролики", unknown: "Статус неясен",
};
const DETAIL_LABELS: Record<string, string> = {
  ambiguous: "Совпадение имён или разные хэши — требуется уточнение",
  conflicting_evidence: "Результаты разных прогонов",
  invalid_manifest: "Не удалось прочитать манифест",
  run_skipped: "Последний запуск пропущен",
  insufficient_evidence: "Нет подтверждённого результата обработки",
  manifest_present: "План сохранён; готовых роликов пока нет",
  run_failed: "Последняя обработка завершилась ошибкой",
  zero_harvest: "Обработка не нашла подходящих клипов",
  input_present: "Исходник найден; обработка ещё не начата",
};

interface Props {
  source: ProjectItem;
  thumbH: number; // thumbnail height in px; width follows 9:16
  onOpen: () => void;
}

/** One source: thumbnail, display name (editable), folder name, counts. */
export function SourceRow({ source: s, thumbH, onOpen }: Props) {
  const qc = useQueryClient();
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState("");
  const [failedPoster,setFailedPoster]=useState<string|null>(null);
  const poster=s.poster_clip?api.thumbUrl(s.stem,s.poster_clip,s.poster_variant):null;
  const hasPoster=!!poster&&failedPoster!==poster;
  const rename = useMutation({
    mutationFn: (name: string | null) => api.renameSource(s.stem, name),
    onSuccess: () => Promise.all([
      qc.invalidateQueries({ queryKey: ["sources"] }),
      qc.invalidateQueries({ queryKey: ["projects"] }),
    ]),
  });

  const start = () => {
    setDraft(s.display_name ?? s.stem);
    setEditing(true);
  };
  const save = () => {
    setEditing(false);
    const v = draft.trim();
    rename.mutate(v === "" || v === s.stem ? null : v);
  };

  return (
    <li className="source-row"
      style={{
        display: "flex", alignItems: "center", gap: 14, padding: thumbH > 60 ? 8 : "4px 8px",
        background: "var(--bg2)", border: "1px solid var(--border)", borderRadius: "var(--radius)",
      }}
    >
      <button className="source-poster" disabled={!s.can_review} onClick={onOpen} aria-label={s.display_name ?? s.stem} style={{ border: "none", padding: 0, background: "none", cursor: "pointer" }}>
        <div className="source-poster-image" style={{ width: Math.round((thumbH * 9) / 16), height: thumbH, background: "var(--bg)", borderRadius: 4, overflow: "hidden" }}>
          {hasPoster ? (
            <img
              src={poster!}
              alt=""
              loading="lazy"
              style={{ width: "100%", height: "100%", objectFit: "cover", display: "block" }}
              onError={()=>setFailedPoster(poster)}
            />
          ) : <span className="project-poster-placeholder" title={s.can_review?"Превью недоступно":"Нет готовых клипов"}><UiIcon name="folder"/></span>}
        </div>
      </button>

      <div className="source-name" style={{ flex: 1, minWidth: 0, display: "flex", flexDirection: "column", gap: 4 }}>
        {editing ? (
          <>
            <input
              autoFocus
              value={draft}
              maxLength={120}
              onChange={(e) => setDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") save();
                if (e.key === "Escape") setEditing(false);
              }}
              onBlur={save}
              style={{ fontSize: 16, padding: "4px 8px", background: "var(--bg)", color: "var(--fg)", border: "1px solid var(--accent)", borderRadius: 6 }}
            />
            <span style={{ color: "var(--fg2)", fontSize: 12 }}>{L.renameHint}</span>
          </>
        ) : (
          <button
            disabled={!s.can_review}
            title={s.display_name??s.stem}
            onClick={onOpen}
            style={{ textAlign: "left", background: "none", border: "none", padding: 0, cursor: "pointer", color: "var(--fg)", fontSize: 16 }}
          >
            <span className="project-name-text">{s.display_name ?? s.stem}</span>
          </button>
        )}
        <span className="project-status" data-status={s.status}>{STATUS_LABELS[s.status]}</span>
        {DETAIL_LABELS[s.detail] && <span className="secondary">{DETAIL_LABELS[s.detail]}</span>}
        {!s.can_review&&<span className="project-next-step secondary">{s.status==="draft"?"Открытие черновика в рабочем редакторе пока недоступно.":s.status==="unprocessed"?"Запуск обработки из интерфейса пока недоступен.":s.detail==="ambiguous"?"Нужно уточнить соответствие источника и результата.":"Нет доступного клипа для просмотра."}</span>}
        {rename.isError&&<span role="alert">Название не сохранено. Повторите правку.</span>}
        {s.display_name && <span style={{ color: "var(--fg2)", fontSize: 12 }}>{L.folder(s.stem)}</span>}
      </div>

      <span className="source-count" style={{ color: "var(--fg2)", fontSize: 13, whiteSpace: "nowrap" }}>
        {L.clipCount(s.clip_count)}{L.variantsCount(s.variant_names.length)}
      </span>
      {!editing && s.can_review && (
        <button className="source-rename"
          onClick={start}
          title={L.rename}
          aria-label={L.rename}
          style={{ background: "none", border: "1px solid var(--border)", borderRadius: 6, color: "var(--fg2)", cursor: "pointer", padding: "4px 8px" }}
        >
          ✎
        </button>
      )}
    </li>
  );
}
