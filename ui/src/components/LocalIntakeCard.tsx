import {useQuery} from "@tanstack/react-query";
import {api,type LocalIntakeView} from "../api/client";

export const localIntakeKey=["local-intake"];
export function useLocalIntake(){
  return useQuery({queryKey:localIntakeKey,queryFn:api.localIntake,retry:false,refetchOnMount:"always"});
}
export function LocalIntakeCard({state}:{state:LocalIntakeView}){
  if(!state.enabled||!state.source_id)return null;
  return <section className="v2-panel" aria-label="Добавленное видео">
    <h3>{state.filename}</h3>
    <p role="status">Видео добавлено на компьютер</p>
    <p className="secondary">{state.width}×{state.height} · {Math.round(state.duration_s??0)} с · {(Number(state.size_bytes)/1048576).toFixed(2)} МиБ</p>
    {state.preview_sha256&&<><video className="wizard-video" aria-label="Совместимый предпросмотр" controls playsInline preload="metadata"
       src={"/api/local-intake/preview?"+new URLSearchParams({sha256:state.preview_sha256})}/>
       <p className="secondary">Первые {Math.round(state.preview_duration_s??0)} с для проверки. Оригинал сохранён без изменений.</p></>}
    <p className="secondary">Автоматический монтаж этого файла ещё не подключён. В тестовом режиме доступен один добавленный исходник.</p>
  </section>;
}
