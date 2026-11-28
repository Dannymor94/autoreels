import {useEffect,useRef,useState} from "react";
import {probeLocalCodec,type CodecProbe} from "../localCodecProbe";
import {probeNativeAac,type AudioProbe} from "../nativeAacProbe";

export function MobileCodecProbe(){
  const [busy,setBusy]=useState(false);
  const [result,setResult]=useState<CodecProbe|null>(null);
  const [url,setUrl]=useState<string|null>(null);
  const [audioResult,setAudioResult]=useState<AudioProbe|null>(null);
  const alive=useRef(true);
  const guard=useRef(false);
  useEffect(()=>{alive.current=true;return()=>{alive.current=false;};},[]);
  useEffect(()=>{
    if(!result?.mp4){setUrl(null);return;}
    const next=URL.createObjectURL(result.mp4);
    setUrl(next);return()=>URL.revokeObjectURL(next);
  },[result]);
  async function run(withAudio=false,montage=false){
    if(guard.current)return;
    guard.current=true;setBusy(true);setResult(null);
    const outcome=await probeLocalCodec(withAudio,montage);
    guard.current=false;
    if(alive.current){setResult(outcome);setBusy(false);}
  }
  async function runAudio(){
    if(guard.current)return;
    guard.current=true;setBusy(true);setAudioResult(null);
    const outcome=await probeNativeAac();
    guard.current=false;
    if(alive.current){setAudioResult(outcome);setBusy(false);}
  }
  return <section aria-label="Локальная проверка кодека">
    <h3>Проверка кодека на этом устройстве</h3>
    <p className="secondary">Шесть цветных кадров создаются, кодируются и декодируются прямо в браузере. Без загрузки файлов или отправки на сервер.</p>
    <button disabled={busy} onClick={()=>void run()}>{busy?"Выполняется проверка…":"Проверить локальный H.264"}</button>
    <button disabled={busy} onClick={()=>void run(true)}>Проверить MP4 со звуком и субтитром</button>
    <button disabled={busy} onClick={()=>void run(false,true)}>Проверить локальную нарезку</button>
    <button disabled={busy} onClick={()=>void runAudio()}>Проверить кодирование AAC</button>
    {audioResult&&<div role="status" data-testid="native-aac-result" data-result={audioResult.status}>
      <p>{audioResult.detail}</p><p>Пакетов: {audioResult.packets} · декодировано отсчётов: {audioResult.samples}</p>
    </div>}
    {result&&<div role="status" data-testid="local-codec-result" data-result={result.status}>
      <p>{result.detail}</p>
      <p>Проверено кадров: {result.frames} · {result.elapsedMs} мс</p>
      {result.decodedSourceFrames!==undefined&&<p>Декодировано исходных кадров: {result.decodedSourceFrames}</p>}
      {url&&result.mp4&&<><video src={url} controls playsInline preload="metadata" width={96} height={160} aria-label="Локальный тестовый MP4"/>
        <p>MP4 · {result.mp4.size} байт · {result.montage?"0,4":"0,2"} с · {result.av?"тестовый AAC и субтитр":"без звука"}</p>
        <a href={url} download={result.montage?"autoreels-local-cut-fixture.mp4":result.av?"autoreels-local-av-fixture.mp4":"autoreels-local-fixture.mp4"}>Сохранить тестовый MP4</a></>}
    </div>}
    <p className="secondary">Это локальный тестовый MP4, не экспорт проекта. Нарезка декодирует 18 кадров тестового исходника H.264, затем кодирует 12 выбранных кадров: третий фрагмент, затем первый; второй исключён. Режим со звуком использует заранее закодированный синтетический тон 440 Гц и один вшитый тестовый субтитр. Нативный AAC проверяется отдельно, без подмены заранее закодированным звуком. Экспорт проекта, потребление памяти и физические смартфоны ещё не подтверждены. Рендер проекта остаётся отключён.</p>
  </section>;
}
