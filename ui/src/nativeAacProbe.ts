/** Bounded native AAC-LC capability probe. No pre-encoded fallback, no media IO.
 * Structural declarations keep the app compatible with DOM libs lacking audio WebCodecs. */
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
