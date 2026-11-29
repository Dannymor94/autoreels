import {useState} from "react";
const modes=[
  {id:"auto",label:"Автомонтаж",detail:"Предложения коротких роликов из длинного видео."},
  {id:"manual",label:"Ручной монтаж",detail:"Самостоятельный выбор фрагментов."},
  {id:"clean",label:"Очистка длинного видео",detail:"Предложения удалить повторы и неудачные дубли."}
] as const;
export function ProjectWizard({onClose}:{onClose:()=>void}){
  const [step,setStep]=useState(0),[source,setSource]=useState<{name:string;size:number}|null>(null);
  const [mode,setMode]=useState<(typeof modes)[number]["id"]>("auto");
  return <section className="v2-panel" aria-label="Создание проекта">
    <div className="v2-inline"><h2>Создание проекта</h2><span className="secondary">Предварительная настройка</span></div>
    <ol className="wizard-steps">{["Видео","Режим","Проверка"].map((n,i)=><li key={n} aria-current={i===step?"step":undefined}>{i+1}. {n}</li>)}</ol>
    {step===0&&<><label className="wizard-file">Выбрать видео<input aria-label="Выбрать видео" className="v2-input" type="file" accept="video/*,.mp4,.mov,.webm" onChange={e=>{
      const file=e.currentTarget.files?.[0];setSource(file?{name:file.name,size:file.size}:null);
    }}/></label>
    {source&&<p>{source.name} · {(source.size/1048576).toFixed(2)} МиБ</p>}
    <p className="secondary">Сейчас сохраняются только имя и размер в памяти экрана. Файл не читается и не отправляется.</p></>}
    {step===1&&<fieldset className="wizard-mode"><legend>Как обработать видео?</legend>{modes.map(m=><label key={m.id}><input type="radio" name="project-mode" checked={mode===m.id} onChange={()=>setMode(m.id)}/><span><strong>{m.label}</strong><small>{m.detail}</small></span></label>)}</fieldset>}
    {step===2&&<><h3>Локальный черновик</h3><p>{source?.name} · {modes.find(m=>m.id===mode)?.label}</p>
      <p className="secondary">Проект ещё не создан. Реальный импорт и запуск обработки не подключены. Черновик исчезает при выходе или перезагрузке.</p>
      <button className="v2-primary" disabled type="button">Начать обработку</button></>}
    <div className="wizard-actions">
      <button className="v2-button" type="button" onClick={()=>step?setStep(s=>s-1):onClose()}>{step?"Назад":"Отменить"}</button>
      {step<2?<button className="v2-primary" disabled={!source} type="button" onClick={()=>setStep(s=>s+1)}>Продолжить</button>:
        <button className="v2-button" type="button" onClick={onClose}>Закрыть черновик</button>}
    </div>
  </section>;
}
