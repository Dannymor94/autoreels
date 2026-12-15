import { useEffect } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { TopBar } from "./components/TopBar";
import { Navigation } from "./components/Navigation";
import { Sources } from "./screens/Sources";
import { Overview } from "./screens/Overview";
import { Source } from "./screens/Source";
import { ExportSetup } from "./screens/ExportSetup";
import { Jobs } from "./screens/Jobs";
import { DemoWorkspace,ScopedEditorWorkspace } from "./screens/DemoWorkspace";
import { ProjectWizard } from "./components/ProjectWizard";
import { persist } from "./lib/persist";
import { formatRoute, navigate, useRoute } from "./lib/route";
import "./theme.css";

const queryClient = new QueryClient();
persist.applyTheme(persist.theme());

// Opening the app without an address → go back to where the owner was.
if (!location.hash || location.hash === "#") {
  const last = persist.lastRoute();
  if (last) history.replaceState(null, "", last);
}

function Router() {
  const route = useRoute();
  // The file picker is a transient view, never a resumable project.
  useEffect(()=>{if(route.name!=="add")persist.setLastRoute(route.name==="editor"&&route.scope?"#/":formatRoute(route));},[route]);

  return (
    <div className="app-shell">
      <TopBar />
      <Navigation route={route} onEditor={()=>navigate({name:"editor"})} />
      <div className="app-content">
      {route.name === "export" && <ExportSetup key={formatRoute(route)} route={route} />}
      {route.name === "jobs" && <Jobs />}
      {route.name === "add" && <main className="workspace wizard-workspace"><ProjectWizard key={route.from} onClose={()=>navigate({name:route.from},true)}/></main>}
      {route.name === "settings" && <ExportSetup route={{name:"export"}} settings />}
      {route.name === "editor" && (route.scope?<ScopedEditorWorkspace key={formatRoute(route)} scope={route.scope}/>:<DemoWorkspace />)}
      {route.name === "sources" && <Sources onSelect={(stem) => navigate({ name: "overview", stem })} />}
      {route.name === "overview" && (
        <Overview
          key={route.stem}
          stem={route.stem}
          onBack={() => navigate({ name: "sources" })}
          onOpen={(clip, variant) => navigate({ name: "review", stem: route.stem, clip, variant })}
        />
      )}
      {route.name === "review" && (
        <Source
          key={route.stem}
          stem={route.stem}
          initialClip={route.clip}
          initialVariant={route.variant}
          onBack={() => navigate({ name: "overview", stem: route.stem })}
          onChange={(clip, variant) => navigate({ name: "review", stem: route.stem, clip, variant }, true)}
        />
      )}
      </div>
    </div>
  );
}

export default function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <Router />
    </QueryClientProvider>
  );
}
