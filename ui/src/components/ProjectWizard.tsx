import {useEffect,useState} from "react";

// Selection-only until the local source admission contract is integrated.
// A browser decode result is not a trusted file/codec integrity check.
type VideoMetadata={width:number;height:number;duration:number};
type LocalSource={file:File;url:string;metadata:VideoMetadata|null;status:"loading"|"ready"|"timeout"|"unsupported"};
const validFile=(file:File)=>file.size>0&&file.name.length<=240&&!/[\u0000-\u001f\u007f]/.test(file.name)&&/\.(mp4|mov|webm)$/i.test(file.name);
function durationLabel(seconds:number){
  const n=Math.floor(seconds),h=Math.floor(n/3600),m=Math.floor(n%3600/60),s=n%60;
  return (h?h+":":"")+String(m).padStart(2,"0")+":"+String(s).padStart(2,"0");
}
export function ProjectWizard({onClose}:{onClose:()=>void}){
  const [file,setFile]=useState<File|null>(null);
  const [source,setSource]=useState<LocalSource|null>(null),[selectionError,setSelectionError]=useState(false);
  useEffect(()=>{
    if(!file)return;
    const url=URL.createObjectURL(file);
    setSource({file,url,metadata:null,status:"loading"});
    return ()=>URL.revokeObjectURL(url);
  },[file]);
  const active=source?.file===file?source:null;
  useEffect(()=>{
    if(!active||active.status!=="loading")return;
    const url=active.url;
    const timer=window.setTimeout(()=>setSource(old=>old?.url===url&&old.status==="loading"?{...old,status:"timeout"}:old),15000);
    return ()=>window.clearTimeout(timer);
  },[active]);
  function loaded(video:HTMLVideoElement,url:string){
    const metadata={width:video.videoWidth,height:video.videoHeight,duration:video.duration};
    const valid=metadata.width>0&&metadata.height>0&&Number.isFinite(metadata.duration)&&metadata.duration>0;
    setSource(old=>old?.url===url?{...old,metadata:valid?metadata:null,status:valid?"ready":"unsupported"}:old);
  }
  function failed(url:string){
    setSource(old=>old?.url===url?{...old,metadata:null,status:"unsupported"}:old);
  }
  return <section className="v2-panel" aria-label="Добавление видео">
    <div className="wizard-heading"><h2>Добавить видео</h2><button className="v2-button" type="button" onClick={onClose}>Закрыть</button></div>
    <p role="status">Пока доступен только просмотр файла. Обработка собственных видео ещё не подключена.</p>
    <label className="wizard-file wizard-file-picker"><span className="v2-button">{file?"Заменить видео":"Выбрать видео"}</span><input aria-label="Выбрать видео" type="file" accept=".mp4,.mov,.webm,video/mp4,video/quicktime,video/webm" onChange={e=>{
      const chosen=e.currentTarget.files?.[0];if(!chosen)return;
      e.currentTarget.value="";
      const valid=validFile(chosen);
      setSelectionError(!valid);setSource(null);setFile(valid?chosen:null);
    }}/></label>
    {file?<p className="wizard-source-name">Выбрано: {file.name} · {(file.size/1048576).toFixed(2)} МиБ</p>:<p className="secondary">Видео ещё не выбрано.</p>}
    {selectionError&&<p role="alert">Выберите непустой файл MP4, MOV или WebM.</p>}
    {active&&active.status!=="unsupported"&&<video key={active.url} aria-label="Локальный предпросмотр видео" className="wizard-video"
      src={active.url} preload="metadata" playsInline controls onLoadedMetadata={e=>loaded(e.currentTarget,active.url)} onError={()=>failed(active.url)}/>}
    {file&&(!active||active.status==="loading")&&<p role="status">Открываем предпросмотр…</p>}
    {active?.status==="ready"&&active.metadata&&<p role="status">Предпросмотр доступен: {active.metadata.width}×{active.metadata.height} · {durationLabel(active.metadata.duration)}</p>}
    {active?.status==="timeout"&&<p role="status">Предпросмотр загружается дольше обычного. Можно подождать или выбрать другое видео. Это не означает, что файл повреждён.</p>}
    {active?.status==="unsupported"&&<p role="alert">Браузер не смог открыть предпросмотр. Сам файл не проверен. Можно выбрать другое видео.</p>}
    <p className="secondary">Файл остаётся на устройстве. После закрытия выбор не сохраняется.</p>
  </section>;
}
