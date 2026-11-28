/** Explicit, bounded on-device codec experiment; not a renderer or target registration. */
import {muxFixtureMp4} from "./fixtureMp4";
import {fixtureTone} from "./fixtureAudio";
export type CodecProbe = {status:"pass"|"unsupported"|"failed";detail:string;frames:number;elapsedMs:number;mp4?:Blob;av?:boolean;montage?:boolean;decodedSourceFrames?:number};

export async function probeLocalCodec(withAudio=false,montage=false):Promise<CodecProbe>{
  const started=performance.now();
  const result=(status:CodecProbe["status"],detail:string,frames=0):CodecProbe=>
    ({status,detail,frames,elapsedMs:Math.round(performance.now()-started)});
  if(!globalThis.isSecureContext||typeof VideoEncoder==="undefined"||
     typeof VideoDecoder==="undefined"||typeof VideoFrame==="undefined"){
    return result("unsupported","WebCodecs недоступен в этом браузере или контексте.");
  }
  let encoder:VideoEncoder|undefined,decoder:VideoDecoder|undefined;
  let timer:ReturnType<typeof setTimeout>|undefined;
  let stopped=false;
  if(withAudio&&montage)return result("failed","Несовместимые тестовые режимы.");
  // Source: three six-frame runs (red, green, blue). Keep blue then red.
  const sourceFrames=montage?[12,13,14,15,16,17,0,1,2,3,4,5]:[0,1,2,3,4,5];
  const count=sourceFrames.length,width=96,height=160;
  const isRed=(i:number)=>montage?sourceFrames[i]<6:i<3;
  const timestamps=Array.from({length:count},(_,i)=>Math.round(i*1_000_000/30));
  const deadline=new Promise<never>((_,reject)=>{
    timer=setTimeout(()=>{stopped=true;reject(new Error("timeout"));},8000);
  });
  const canvas=document.createElement("canvas");
  canvas.width=width;canvas.height=height;
  const ctx=canvas.getContext("2d",{willReadFrequently:true});
  if(!ctx){clearTimeout(timer);return result("unsupported","Canvas 2D недоступен.");}
  try{
    const experiment=async():Promise<CodecProbe>=>{
      const config:VideoEncoderConfig={codec:"avc1.42001f",width,height,framerate:30,bitrate:250_000,latencyMode:"realtime",avc:{format:"avc"}};
      const support=await VideoEncoder.isConfigSupported(config);
      if(stopped)throw new Error("timeout");
      if(!support.supported)return result("unsupported","Кодирование H.264 не поддерживается.");
      let codecError=false;
      const selected=new Map<number,ImageData>();
      let decodedSourceFrames=0;
      if(montage){
        // Materialize an encoded source independently of the output order.
        const sourceTimes=Array.from({length:18},(_,i)=>Math.round(i*1_000_000/30));
        const sourceChunks:EncodedVideoChunk[]=[];
        let sourceConfig:VideoDecoderConfig|undefined;
        encoder=new VideoEncoder({output:(chunk,metadata)=>{
          if(stopped)return;
          if(sourceChunks.length>=18||!chunk.byteLength||chunk.byteLength>1024*1024){codecError=true;return;}
          sourceChunks.push(chunk);
          if(metadata?.decoderConfig)sourceConfig=metadata.decoderConfig;
        },error:()=>{codecError=true;}});
        encoder.configure(config);
        for(let i=0;i<18;i++){
          ctx.fillStyle=["#ff0000","#00ff00","#0000ff"][Math.floor(i/6)];
          ctx.fillRect(0,0,width,height);
          const frame=new VideoFrame(canvas,{timestamp:sourceTimes[i],duration:33333});
          try{encoder.encode(frame,{keyFrame:i%6===0});}finally{frame.close();}
        }
        await encoder.flush();
        if(stopped||codecError||sourceChunks.length!==18||!sourceConfig||
           sourceChunks.some((chunk,i)=>chunk.timestamp!==sourceTimes[i]))throw Error("source encode");
        encoder.close();encoder=undefined;
        const sourceSupport=await VideoDecoder.isConfigSupported(sourceConfig);
        if(stopped)throw Error("timeout");
        if(!sourceSupport.supported)return result("unsupported","Декодирование исходного H.264 не поддерживается.");
        const seenSource=new Set<number>();
        decoder=new VideoDecoder({output:frame=>{
          try{
            if(stopped)return;
            const index=sourceTimes.indexOf(frame.timestamp);
            if(index<0||seenSource.has(index)||frame.displayWidth!==width||frame.displayHeight!==height){codecError=true;return;}
            ctx.drawImage(frame,0,0,width,height);
            const rgb=ctx.getImageData(width/2,height/2,1,1).data,channel=Math.floor(index/6);
            if(rgb[channel]-Math.max(rgb[(channel+1)%3],rgb[(channel+2)%3])<100){codecError=true;return;}
            seenSource.add(index);
            if(sourceFrames.includes(index))selected.set(index,ctx.getImageData(0,0,width,height));
          }catch{codecError=true;}finally{frame.close();}
        },error:()=>{codecError=true;}});
        decoder.configure(sourceConfig);
        for(const chunk of sourceChunks)decoder.decode(chunk);
        await decoder.flush();
        if(stopped||codecError||seenSource.size!==18||selected.size!==count)throw Error("source decode");
        decodedSourceFrames=seenSource.size;
        decoder.close();decoder=undefined;
      }
      const chunks:EncodedVideoChunk[]=[];
      let decoderConfig:VideoDecoderConfig|undefined;
      encoder=new VideoEncoder({output:(chunk,metadata)=>{
        if(chunks.length>=count||chunk.byteLength>1024*1024){codecError=true;return;}
        chunks.push(chunk);
        if(metadata?.decoderConfig)decoderConfig=metadata.decoderConfig;
      },error:()=>{codecError=true;}});
      encoder.configure(config);
      for(let i=0;i<count;i++){
        if(montage){
          const source=selected.get(sourceFrames[i]);
          if(!source)throw Error("missing decoded source frame");
          ctx.putImageData(source,0,0);
          selected.delete(sourceFrames[i]);
        }else{
          ctx.fillStyle=isRed(i)?"#ff0000":"#0000ff";
          ctx.fillRect(0,0,width,height);
        }
        if(withAudio||montage){
          // A fixed Russian subtitle is composited before encoding, not an external track.
          ctx.fillStyle="#000000";ctx.fillRect(0,126,width,26);
          ctx.fillStyle="#ffffff";ctx.font="bold 12px sans-serif";
          ctx.textAlign="center";ctx.textBaseline="middle";
          ctx.fillText(montage?(isRed(i)?"Первый":"Третий"):"Тест",width/2,139);
        }
        const frame=new VideoFrame(canvas,{timestamp:timestamps[i],duration:33333});
        try{encoder.encode(frame,{keyFrame:i===0||(montage&&i===6)});}finally{frame.close();}
      }
      await encoder.flush();
      if(stopped||codecError||chunks.length!==count||!decoderConfig)throw new Error("encoder");
      const decodeSupport=await VideoDecoder.isConfigSupported(decoderConfig);
      if(stopped)throw new Error("timeout");
      if(!decodeSupport.supported)return result("unsupported","Декодирование этого профиля H.264 не поддерживается.");
      const seen=new Set<number>();
      decoder=new VideoDecoder({output:frame=>{
        try{
          const index=timestamps.indexOf(frame.timestamp);
          if(index<0||seen.has(index)||frame.displayWidth!==width||frame.displayHeight!==height){codecError=true;return;}
          ctx.drawImage(frame,0,0,width,height);
          const pixel=ctx.getImageData(width/2,height/2,1,1).data;
          if(isRed(index)?pixel[0]-pixel[2]<100:pixel[2]-pixel[0]<100){codecError=true;return;}
          seen.add(index);
        }catch{codecError=true;}finally{frame.close();}
      },error:()=>{codecError=true;}});
      decoder.configure(decoderConfig);
      for(const chunk of chunks)decoder.decode(chunk);
      await decoder.flush();
      if(stopped||codecError||seen.size!==count)throw new Error("decoder");
      // Only a fixed no-reordering fixture is accepted by the minimal muxer.
      const description=decoderConfig.description;
      if(!description||chunks.some((chunk,i)=>chunk.timestamp!==timestamps[i]))
        throw new Error("unsupported fixture sample layout");
      const avcc=ArrayBuffer.isView(description)?
        new Uint8Array(description.buffer,description.byteOffset,description.byteLength):
        new Uint8Array(description);
      const samples=chunks.map(chunk=>{
        const data=new Uint8Array(chunk.byteLength);
        chunk.copyTo(data);
        return {data,key:chunk.type==="key"};
      });
      const mp4=muxFixtureMp4(samples,avcc,withAudio?fixtureTone():undefined);
      return {...result("pass",montage?"Локальная тестовая нарезка сформирована.":withAudio?"Локальный MP4 с тестовым звуком и текстом сформирован.":"Локальное кодирование и декодирование H.264 подтверждено.",seen.size),
        av:withAudio,montage,...(montage?{decodedSourceFrames}:{}),mp4:new Blob([mp4],{type:"video/mp4"})};
    };
    return await Promise.race([experiment(),deadline]);
  }catch{return result("failed","Кодек не завершил проверку кадров. Рендер не подтверждён.");}
  finally{
    stopped=true;clearTimeout(timer);
    if(encoder&&encoder.state!=="closed")encoder.close();
    if(decoder&&decoder.state!=="closed")decoder.close();
  }
}
