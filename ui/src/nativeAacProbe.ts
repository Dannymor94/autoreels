/** Bounded native AAC-LC capability probe. No pre-encoded fallback, no media IO.
 * Structural declarations keep the app compatible with DOM libs lacking audio WebCodecs. */
import type {NativeFixtureAudio} from "./fixtureMp4";
type AudioConfig={codec:string;sampleRate:number;numberOfChannels:number;bitrate?:number;description?:AllowSharedBufferSource};
type Chunk={byteLength:number;timestamp:number;copyTo:(dest:Uint8Array)=>void};
type Pcm={numberOfFrames:number;numberOfChannels:number;sampleRate:number;copyTo:(dest:Float32Array,options:{planeIndex:number;format:"f32-planar"})=>void;close:()=>void};
type Codec={state:string;flush:()=>Promise<void>;close:()=>void;configure:(c:AudioConfig)=>void};
type Encoder=Codec&{encode:(data:Pcm)=>void};
type Decoder=Codec&{decode:(chunk:Chunk)=>void};
type EncoderCtor={new(init:{output:(chunk:Chunk,metadata?:{decoderConfig?:AudioConfig})=>void;error:()=>void}):Encoder;isConfigSupported:(c:AudioConfig)=>Promise<{supported:boolean}>};
type DecoderCtor={new(init:{output:(data:Pcm)=>void;error:()=>void}):Decoder;isConfigSupported:(c:AudioConfig)=>Promise<{supported:boolean}>};
type DataCtor={new(init:{format:"f32";sampleRate:number;numberOfFrames:number;numberOfChannels:number;timestamp:number;data:Float32Array}):Pcm};
export type AudioProbe={status:"pass"|"unsupported"|"failed";detail:string;packets:number;samples:number};
export async function probeNativeAac():Promise<AudioProbe>{
  const result=(status:AudioProbe["status"],detail:string,packets=0,samples=0):AudioProbe=>({status,detail,packets,samples});
  const g=globalThis as unknown as {AudioEncoder?:EncoderCtor;AudioDecoder?:DecoderCtor;AudioData?:DataCtor};
  const E=g.AudioEncoder,D=g.AudioDecoder,A=g.AudioData;
  if(!globalThis.isSecureContext||!E||!D||!A)return result("unsupported","Нативные аудиокодеки недоступны.");
  let encoder:Encoder|undefined,decoder:Decoder|undefined,timer:ReturnType<typeof setTimeout>|undefined;
  let stopped=false,failed=false;
  const deadline=new Promise<never>((_,reject)=>{timer=setTimeout(()=>{stopped=true;reject(Error("timeout"));},8000);});
  const active=()=>{if(stopped||failed)throw Error("codec stopped");};
  try{
    const work=async():Promise<AudioProbe>=>{
      const config={codec:"mp4a.40.2",sampleRate:48000,numberOfChannels:1,bitrate:64000};
      const support=await E.isConfigSupported(config);active();
      if(!support.supported)return result("unsupported","Нативное кодирование AAC-LC не поддерживается.");
      const chunks:Chunk[]=[];let decoderConfig:AudioConfig|undefined;
      encoder=new E({output:(chunk,metadata)=>{
        if(stopped)return;
        if(chunks.length>=32||!chunk.byteLength||chunk.byteLength>8192||
           (chunks.length>0&&chunk.timestamp<=chunks[chunks.length-1].timestamp)){failed=true;return;}
        chunks.push(chunk);if(metadata?.decoderConfig)decoderConfig=metadata.decoderConfig;
      },error:()=>{failed=true;}});
      encoder.configure(config);
      for(let i=0;i<24;i++){
        const pcm=Float32Array.from({length:1024},(_,j)=>0.25*Math.sin(2*Math.PI*440*(i*1024+j)/48000));
        const frame=new A({format:"f32",sampleRate:48000,numberOfFrames:1024,numberOfChannels:1,
          timestamp:Math.round(i*1024*1e6/48000),data:pcm});
        try{encoder.encode(frame);}finally{frame.close();}
      }
      await encoder.flush();active();
      const dc=decoderConfig;
      if(chunks.length<23||chunks.length>27||!dc||dc.codec!=="mp4a.40.2"||dc.sampleRate!==48000||dc.numberOfChannels!==1||!dc.description)throw Error("AAC config");
      const supported=await D.isConfigSupported(dc);active();
      if(!supported.supported)return result("unsupported","Кодирование AAC доступно, декодирование этого профиля — нет.");
      let count=0,energy=0,crossings=0,previous=0;
      decoder=new D({output:pcm=>{
        try{
          if(stopped)return;
          if(pcm.sampleRate!==48000||pcm.numberOfChannels!==1||pcm.numberOfFrames>8192||count+pcm.numberOfFrames>32768){failed=true;return;}
          const samples=new Float32Array(pcm.numberOfFrames);
          pcm.copyTo(samples,{planeIndex:0,format:"f32-planar"});
          for(const value of samples){
            if(!Number.isFinite(value)){failed=true;return;}
            if(count>=2048){energy+=value*value;if((value<0&&previous>=0)||(value>=0&&previous<0))crossings++;}
            previous=value;count++;
          }
        }catch{failed=true;}finally{pcm.close();}
      },error:()=>{failed=true;}});
      decoder.configure(dc);for(const chunk of chunks)decoder.decode(chunk);
      await decoder.flush();active();
      if(count<23000||count>28672||Math.sqrt(energy/(count-2048))<0.05||
         Math.abs(crossings*48000/(2*(count-2048))-440)>70)throw Error("PCM");
      return result("pass","AAC-LC закодирован и декодирован непосредственно на устройстве.",chunks.length,count);
    };
    return await Promise.race([work(),deadline]);
  }catch{return result("failed","Нативный AAC не прошёл проверку. Подмены звука нет.");}
  finally{stopped=true;clearTimeout(timer);if(encoder&&encoder.state!=="closed")encoder.close();if(decoder&&decoder.state!=="closed")decoder.close();}
}


export type SoundtrackPlan={track:1|2;volume:number;fade:boolean;duck:boolean;sha256:string};
const RATE=48000,PACKET=1024;
const ASSETS={
  1:"bc3958b6f5909418997f946676bb9212c473038d732790540f3f150c8e3113d9",
  2:"2fb760b6b863eb3f0b8a575e72750c99705e1d1143c89308760c6ba8060fee1f"
} as const;
export function fixtureSoundtrack(code:number[]|null|undefined,assets:readonly {number:number;sha256:string}[]):SoundtrackPlan|null{
  if(!code?.length)return null;
  const [track,volume,fade,duck]=code;
  if(code.length!==4||(track!==1&&track!==2)||![10,20,30].includes(volume)||![0,1].includes(fade)||![0,1].includes(duck))
    throw Error("Некорректный тестовый звук.");
  const matched=assets.filter(a=>a.number===track);
  if(matched.length!==1||matched[0].sha256!==ASSETS[track])throw Error("Тестовый звук не подтверждён.");
  return {track,volume:volume/100,fade:!!fade,duck:!!duck,sha256:ASSETS[track]};
}
function waitAudio<T>(work:Promise<T>,signal:AbortSignal):Promise<T>{
  return new Promise((resolve,reject)=>{
    const stop=()=>{signal.removeEventListener("abort",stop);reject(Error("Экспорт звука отменён."));};
    work.then(v=>{signal.removeEventListener("abort",stop);resolve(v);},e=>{signal.removeEventListener("abort",stop);reject(e);});
    if(signal.aborted)stop();else signal.addEventListener("abort",stop,{once:true});
  });
}
export async function encodeFixtureSoundtrack(plan:SoundtrackPlan,videoFrames:number,signal:AbortSignal):Promise<NativeFixtureAudio>{
  const g=globalThis as unknown as {AudioEncoder?:EncoderCtor;AudioDecoder?:DecoderCtor;AudioData?:DataCtor};
  const E=g.AudioEncoder,D=g.AudioDecoder,A=g.AudioData;
  const unavailable=()=>Error("Нативный AAC-LC недоступен. MP4 со звуком не сформирован.");
  if(!globalThis.isSecureContext||!E||!D||!A)throw unavailable();
  const config={codec:"mp4a.40.2",sampleRate:RATE,numberOfChannels:1,bitrate:64000};
  if(!Number.isInteger(videoFrames)||videoFrames<1||videoFrames>180||plan.sha256!==ASSETS[plan.track])throw Error("Некорректный план звука.");
  const support=await waitAudio(E.isConfigSupported(config),signal);
  if(!support.supported)throw unavailable();
  let encoder:Encoder|undefined,decoder:Decoder|undefined,failed=false,stopped=false;
  const live=()=>{if(signal.aborted||failed)throw Error("Кодирование звука не подтверждено.");};
  try{
    const response=await waitAudio(fetch("/synthetic-soundtrack-"+plan.track+".wav",{signal,cache:"no-store"}),signal);
    if(!response.ok)throw Error("Тестовый звук недоступен.");
    const blob=await waitAudio(response.blob(),signal);
    if(blob.size!==8044)throw Error("Неожиданный размер звука.");
    const raw=await waitAudio(blob.arrayBuffer(),signal);
    const sha=Array.from(new Uint8Array(await waitAudio(crypto.subtle.digest("SHA-256",raw),signal)),n=>n.toString(16).padStart(2,"0")).join("");
    if(sha!==plan.sha256)throw Error("Тестовый звук изменился.");
    const context=new OfflineAudioContext(1,1,RATE);
    const decoded=await waitAudio(context.decodeAudioData(raw),signal);live();
    if(decoded.sampleRate!==RATE||decoded.numberOfChannels!==1||decoded.length<1000||decoded.length>RATE*2)
      throw Error("Некорректный WAV.");
    const source=decoded.getChannelData(0),count=videoFrames*1600,packets=Math.ceil(count/PACKET);
    const chunks:Chunk[]=[];let description:AudioConfig|undefined;
    encoder=new E({output:(chunk,meta)=>{
      if(stopped)return;
      if(chunks.length>=packets||!chunk.byteLength||chunk.byteLength>8192||
         Math.abs(chunk.timestamp-Math.round(chunks.length*PACKET*1e6/RATE))>1){failed=true;return;}
      chunks.push(chunk);if(meta?.decoderConfig)description=meta.decoderConfig;
    },error:()=>{failed=true;}});
    encoder.configure(config);
    for(let i=0;i<packets;i++){
      live();
      const pcm=Float32Array.from({length:PACKET},(_,j)=>{
        const at=i*PACKET+j;
        if(at>=count)return 0;
        const fade=plan.fade?Math.max(0,Math.min(1,at/(RATE/2),(count-at)/(RATE/2))):1;
        // The source is intentionally silent; there is no speech to duck.
        return source[at%source.length]*plan.volume*fade;
      });
      const frame=new A({format:"f32",sampleRate:RATE,numberOfFrames:PACKET,numberOfChannels:1,
        timestamp:Math.round(i*PACKET*1e6/RATE),data:pcm});
      try{encoder.encode(frame);}finally{frame.close();}
    }
    await waitAudio(encoder.flush(),signal);live();
    const dc=description;
    if(chunks.length!==packets||!dc||dc.codec!=="mp4a.40.2"||dc.sampleRate!==RATE||dc.numberOfChannels!==1||!dc.description)
      throw Error("Тайминг AAC не подтверждён. MP4 со звуком не сформирован.");
    const rawAsc=dc.description;
    const asc=Uint8Array.from(ArrayBuffer.isView(rawAsc)?new Uint8Array(rawAsc.buffer,rawAsc.byteOffset,rawAsc.byteLength):new Uint8Array(rawAsc));
    if(asc.length<2||asc.length>16||asc[0]!==0x11||asc[1]!==0x88)throw Error("Профиль AAC не поддерживается.");
    if(!(await waitAudio(D.isConfigSupported(dc),signal)).supported)throw unavailable();
    let samples=0,energy=0;
    decoder=new D({output:pcm=>{
      try{
        if(stopped)return;
        if(pcm.sampleRate!==RATE||pcm.numberOfChannels!==1||pcm.numberOfFrames>8192||samples+pcm.numberOfFrames>packets*PACKET){failed=true;return;}
        const buf=new Float32Array(pcm.numberOfFrames);
        pcm.copyTo(buf,{planeIndex:0,format:"f32-planar"});
        for(const v of buf){if(!Number.isFinite(v)){failed=true;return;}energy+=v*v;}
        samples+=buf.length;
      }catch{failed=true;}finally{pcm.close();}
    },error:()=>{failed=true;}});
    decoder.configure(dc);for(const chunk of chunks)decoder.decode(chunk);
    await waitAudio(decoder.flush(),signal);live();
    if(samples!==packets*PACKET||Math.sqrt(energy/samples)<0.0001)
      throw Error("Проверка аудиодорожки не пройдена.");
    return {asc,samples:chunks.map(chunk=>{const data=new Uint8Array(chunk.byteLength);chunk.copyTo(data);return data;})};
  }finally{stopped=true;if(encoder&&encoder.state!=="closed")encoder.close();if(decoder&&decoder.state!=="closed")decoder.close();}
}
