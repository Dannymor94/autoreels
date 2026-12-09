/** Remember where the owner stopped. Local to this browser; failures are ignored on purpose. */

const LAST_ROUTE = "arl.lastRoute";
const VIEW = "arl.view";
const SIZE = "arl.size";
const posKey = (stem: string) => `arl.pos.${stem}`;

export interface Position {
  clip: string;
  variant: string;
  t: number;
}

export type ViewMode = "grid" | "list";
export type ThemeMode="dark"|"light"|"system";
export type EditingMode="auto"|"manual";
export type EditorTool="cut"|"frame"|"sound"|"visual"|"transition"|"history"|"export";

/** Thumbnail scale for lists and grids. One setting for the whole app. */
export type SizeMode = "s" | "m" | "l";

function read<T>(key: string): T | null {
  try {
    const store = location.protocol === "https:" ? sessionStorage : localStorage;
    const raw = store.getItem(key);
    return raw ? (JSON.parse(raw) as T) : null;
  } catch {
    return null;
  }
}

function write(key: string, value: unknown): void {
  try {
    const store = location.protocol === "https:" ? sessionStorage : localStorage;
    if (value === null) store.removeItem(key);
    else store.setItem(key, JSON.stringify(value));
  } catch {
    /* storage full or disabled — not important */
  }
}

export const persist = {
  compactProjects: ():boolean => read<boolean>("arl.compactProjects")===true,
  setCompactProjects: (value:boolean) => write("arl.compactProjects",value),
  mobileFocus: ():boolean => read<boolean>("arl.mobileFocus")!==false,
  setMobileFocus: (value:boolean) => write("arl.mobileFocus",value),
  editingMode: ():EditingMode => read<EditingMode>("arl.editingMode")==="manual"?"manual":"auto",
  setEditingMode: (mode:EditingMode) => write("arl.editingMode",mode),
  editorTool: ():EditorTool => {const t=read<EditorTool>("arl.editorTool");return t&&["cut","frame","sound","visual","transition","history","export"].includes(t)?t:"cut";},
  setEditorTool: (tool:EditorTool) => write("arl.editorTool",tool),
  theme: ():ThemeMode => {const t=read<ThemeMode>("arl.theme");return t==="light"||t==="system"?t:"dark";},
  setTheme: (theme:ThemeMode) => write("arl.theme",theme),
  applyTheme: (theme:ThemeMode) => {if(theme==="system")delete document.documentElement.dataset.theme;else document.documentElement.dataset.theme=theme;},
  lastRoute: () => read<string>(LAST_ROUTE),
  setLastRoute: (hash: string) => write(LAST_ROUTE, hash),
  view: (): ViewMode => (read<ViewMode>(VIEW) === "list" ? "list" : "grid"),
  setView: (v: ViewMode) => write(VIEW, v),
  size: (): SizeMode => {
    const v = read<SizeMode>(SIZE);
    return v === "m" || v === "l" ? v : "s";
  },
  setSize: (v: SizeMode) => write(SIZE, v),
  position: (stem: string) => read<Position>(posKey(stem)),
  setPosition: (stem: string, pos: Position) => write(posKey(stem), pos),
};
