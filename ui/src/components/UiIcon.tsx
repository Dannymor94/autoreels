import type {ReactNode} from "react";
const paths:Record<"folder"|"scissors"|"jobs"|"settings"|"plus"|"undo"|"redo"|"maximize"|"minimize"|"upload"|"play"|"pause"|"info",ReactNode>={
 folder:<path d="M3 7V5a2 2 0 0 1 2-2h4l3 3h7a2 2 0 0 1 2 2v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z"/>,
 scissors:<><circle cx="6" cy="6" r="3"/><circle cx="6" cy="18" r="3"/><path d="m8 8 13 13M8 16 21 3M14 14l-2-2"/></>,
 jobs:<><rect x="4" y="3" width="16" height="18" rx="3"/><path d="m7 9 2 2 3-4m-5 9h10m-3-7h3"/></>,
 settings:<><circle cx="12" cy="12" r="3"/><path d="M12 2v3m0 14v3M2 12h3m14 0h3M5 5l2 2m10 10 2 2M5 19l2-2M17 7l2-2"/><circle cx="12" cy="12" r="8"/></>,
 plus:<path d="M12 5v14M5 12h14"/>,
 undo:<path d="m9 6-5 5 5 5M4 11h10a6 6 0 0 1 6 6"/>,
 redo:<path d="m15 6 5 5-5 5m5-5H10a6 6 0 0 0-6 6"/>,
 maximize:<path d="M8 3H3v5m13-5h5v5M3 16v5h5m13-5v5h-5"/>,
 minimize:<path d="M3 8h5V3m8 0v5h5M8 21v-5H3m13 5v-5h5"/>,
 upload:<path d="M12 16V3m-5 5 5-5 5 5M4 15v5h16v-5"/>,
 play:<path d="m8 5 12 7-12 7Z"/>,
 pause:<path d="M9 5v14M15 5v14"/>,
 info:<><circle cx="12" cy="12" r="9"/><path d="M12 11v6M12 7h.01"/></>,
};
export function UiIcon({name}:{name:keyof typeof paths}){
 return <svg className="ui-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">{paths[name]}</svg>;
}
