import {useEffect,useRef,useState} from "react";
import {probeLocalCodec,type CodecProbe} from "../localCodecProbe";

export function MobileCodecProbe(){
  const [busy,setBusy]=useState(false);
  const [result,setResult]=useState<CodecProbe|null>(null);
  const [url,setUrl]=useState<string|null>(null);
  const alive=useRef(true);
  const guard=useRef(false);
  useEffect(()=>{alive.current=true;return()=>{alive.current=false;};},[]);
  useEffect(()=>{
    if(!result?.mp4){setUrl(null);return;}
    const next=URL.createObjectURL(result.mp4);
    setUrl(next);return()=>URL.revokeObjectURL(next);
  },[result]);
  async function run(withAudio=false){
    if(guard.current)return;
    guard.current=true;setBusy(true);setResult(null);
    const outcome=await probeLocalCodec(withAudio);
    guard.current=false;
    if(alive.current){setResult(outcome);setBusy(false);}
  }
  return <section aria-label="Локальная проверка кодека">
    <h3>Проверка кодека на этом устройстве</h3>
    <p className="secondary">Шесть цветных кадров создаются, кодируются и декодируются прямо в браузере. Без загрузки файлов или отправки на сервер.</p>
    <button disabled={busy} onClick={()=>void run()}>{busy?"Выполняется проверка…":"Проверить локальный H.264"}</button>
    <button disabled={busy} onClick={()=>void run(true)}>Проверить MP4 со звуком и субтитром</button>
    {result&&<div role="status" data-testid="local-codec-result" data-result={result.status}>
      <p>{result.detail}</p>
      <p>Проверено кадров: {result.frames} · {result.elapsedMs} мс</p>
      {url&&result.mp4&&<><video src={url} controls playsInline preload="metadata" width={96} height={160} aria-label="Локальный тестовый MP4"/>
        <p>MP4 · {result.mp4.size} байт · 0,2 с · {result.av?"тестовый AAC и субтитр":"без звука"}</p>
        <a href={url} download={result.av?"autoreels-local-av-fixture.mp4":"autoreels-local-fixture.mp4"}>Сохранить тестовый MP4</a></>}
    </div>}
    <p className="secondary">Это локальный тестовый MP4 из шести кадров, не экспорт проекта. Режим со звуком использует заранее закодированный синтетический тон 440 Гц и один вшитый тестовый субтитр. Кодирование произвольного аудио, монтаж, потребление памяти и физические смартфоны требуют отдельных проверок. Рендер проекта остаётся отключён.</p>
  </section>;
}
