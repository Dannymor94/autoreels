/** Minimal ISO BMFF writer for bounded 96x160, 30 fps, no-reordering AVC fixtures only.
 * Optional fixed AAC-LC tone only. Not a general muxer: no B-frame composition
 * offsets, arbitrary formats, edit lists, fragmented output, or long clips. */
type Sample={data:Uint8Array;key:boolean};
export type NativeFixtureAudio={samples:readonly Uint8Array[];asc:Uint8Array};
const bytes=(...values:number[])=>Uint8Array.from(values);
const ascii=(value:string)=>bytes(...Array.from(value,c=>c.charCodeAt(0)));
const u16=(n:number)=>bytes(n>>>8,n&255);
const u32=(n:number)=>bytes(n>>>24,(n>>>16)&255,(n>>>8)&255,n&255);
const zero=(n:number)=>new Uint8Array(n);
function concat(...parts:Uint8Array[]):Uint8Array{
  const result=new Uint8Array(parts.reduce((n,p)=>n+p.byteLength,0));
  let offset=0;
  for(const part of parts){result.set(part,offset);offset+=part.byteLength;}
  return result;
}
const box=(type:string,...parts:Uint8Array[])=>{
  const data=concat(...parts);
  return concat(u32(data.byteLength+8),ascii(type),data);
};
const full=(type:string,flags:number,...parts:Uint8Array[])=>box(type,u32(flags),...parts);
const matrix=()=>concat(u32(0x10000),u32(0),u32(0),u32(0),u32(0x10000),u32(0),u32(0),u32(0),u32(0x40000000));

const descriptor=(tag:number,...parts:Uint8Array[])=>{
  const data=concat(...parts);
  if(data.length>=128)throw new Error("fixture descriptor too long");
  return concat(bytes(tag,data.length),data);
};
function audioTrack(samples:readonly Uint8Array[],offset:number,asc:Uint8Array):Uint8Array{
  // Mono AAC-LC 48 kHz, complete 1024-sample packets only.
  const rate=48000,duration=samples.length*1024,movieDuration=duration*30000/rate;
  const tkhd=full("tkhd",3,zero(8),u32(2),zero(4),u32(movieDuration),zero(8),
    zero(4),u16(0x100),zero(2),matrix(),zero(8));
  const mdhd=full("mdhd",0,zero(8),u32(rate),u32(duration),u16(0x55c4),zero(2));
  const hdlr=full("hdlr",0,zero(4),ascii("soun"),zero(12),ascii("SoundHandler"),bytes(0));
  const esds=full("esds",0,descriptor(3,u16(2),bytes(0),
    descriptor(4,bytes(0x40,0x15),zero(3),u32(64000),u32(32000),descriptor(5,asc)),
    descriptor(6,bytes(2))));
  const mp4a=box("mp4a",zero(6),u16(1),zero(8),u16(1),u16(16),zero(4),u32(rate*65536),esds);
  const stsd=full("stsd",0,u32(1),mp4a);
  const stts=full("stts",0,u32(1),u32(samples.length),u32(1024));
  const stsc=full("stsc",0,u32(1),u32(1),u32(samples.length),u32(1));
  const stsz=full("stsz",0,u32(0),u32(samples.length),...samples.map(s=>u32(s.length)));
  const stco=full("stco",0,u32(1),u32(offset));
  const dinf=box("dinf",full("dref",0,u32(1),full("url ",1)));
  return box("trak",tkhd,box("mdia",mdhd,hdlr,
    box("minf",full("smhd",0,zero(4)),dinf,box("stbl",stsd,stts,stsc,stsz,stco))));
}

export function muxFixtureMp4(samples:readonly Sample[],avcc:Uint8Array,audio?:readonly Uint8Array[]|NativeFixtureAudio):ArrayBuffer{
  const native=audio&&"samples" in audio?audio:undefined;
  const packets=native?native.samples:audio as readonly Uint8Array[]|undefined;
  const asc=native?native.asc:bytes(0x11,0x88);
  if(packets&&(packets.some(s=>!s.length||s.length>8192)||(!native&&(packets.length!==9||samples.length!==6))||
      (native&&(packets.length!==Math.ceil(samples.length*1600/1024)||asc.length<2||asc.length>16||asc[0]!==0x11||asc[1]!==0x88))))
    throw new Error("unsupported fixture audio");
  // Restrict input to the generated fixture and length-prefixed 4-byte AVC NAL units.
  if(samples.length<1||samples.length>180||!samples[0].key||avcc.length<7||avcc.length>65536||
      avcc[0]!==1||(avcc[4]&3)!==3)throw new Error("unsupported AVC configuration");
  for(const {data} of samples){
    if(!data.length||data.length>1024*1024)throw new Error("fixture sample too large");
    const view=new DataView(data.buffer,data.byteOffset,data.byteLength);
    let offset=0;
    while(offset<data.length){
      if(offset+4>data.length)throw new Error("truncated AVC sample");
      const size=view.getUint32(offset);
      offset+=4;
      if(!size||offset+size>data.length)throw new Error("invalid AVC NAL length");
      offset+=size;
    }
  }
  if(samples.reduce((n,s)=>n+s.data.byteLength,0)>16*1024*1024)throw Error("fixture output too large");
  const timescale=30000,duration=samples.length*1000,width=96,height=160;
  const movieDuration=native?Math.max(duration,native.samples.length*640):duration;
  const ftyp=box("ftyp",ascii("isom"),u32(0x200),ascii("isomiso2avc1mp41"));
  const audioOffset=ftyp.length+8+samples.reduce((n,s)=>n+s.data.length,0);
  const mdat=box("mdat",...samples.map(s=>s.data),...(packets??[]));
  const mvhd=full("mvhd",0,zero(8),u32(timescale),u32(movieDuration),u32(0x10000),
    u16(0x100),zero(10),matrix(),zero(24),u32(audio?3:2));
  const tkhd=full("tkhd",3,zero(8),u32(1),zero(4),u32(duration),zero(8),
    zero(8),matrix(),u32(width*65536),u32(height*65536));
  const mdhd=full("mdhd",0,zero(8),u32(timescale),u32(duration),u16(0x55c4),zero(2));
  const hdlr=full("hdlr",0,zero(4),ascii("vide"),zero(12),ascii("VideoHandler"),bytes(0));
  const vmhd=full("vmhd",1,zero(8));
  const dinf=box("dinf",full("dref",0,u32(1),full("url ",1)));
  const avc1=box("avc1",zero(6),u16(1),zero(16),u16(width),u16(height),
    u32(0x480000),u32(0x480000),zero(4),u16(1),zero(32),u16(24),u16(0xffff),box("avcC",avcc));
  const stsd=full("stsd",0,u32(1),avc1);
  const stts=full("stts",0,u32(1),u32(samples.length),u32(1000));
  const stsc=full("stsc",0,u32(1),u32(1),u32(samples.length),u32(1));
  const stsz=full("stsz",0,u32(0),u32(samples.length),...samples.map(s=>u32(s.data.length)));
  const stco=full("stco",0,u32(1),u32(ftyp.length+8));
  const keys=samples.flatMap((s,i)=>s.key?[u32(i+1)]:[]);
  const stss=full("stss",0,u32(keys.length),...keys);
  const videoTrack=box("trak",tkhd,box("mdia",mdhd,hdlr,
    box("minf",vmhd,dinf,box("stbl",stsd,stts,stsc,stsz,stco,stss))));
  const moov=box("moov",mvhd,videoTrack,...(packets?[audioTrack(packets,audioOffset,asc)]:[]));
  // Copy to an ordinary ArrayBuffer (never shared memory).
  const output=concat(ftyp,mdat,moov);
  return Uint8Array.from(output).buffer;
}
