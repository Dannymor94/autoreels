/** Minimal ISO BMFF writer for the fixed six-frame AVC experiment only.
 * Not a general muxer: no audio, B-frame composition offsets, arbitrary input
 * formats, edit lists, fragmented output, or long clips. */
type Sample={data:Uint8Array;key:boolean};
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

export function muxFixtureMp4(samples:readonly Sample[],avcc:Uint8Array):ArrayBuffer{
  // Restrict input to the generated fixture and length-prefixed 4-byte AVC NAL units.
  if(samples.length!==6||!samples[0].key||avcc.length<7||avcc.length>65536||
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
  const timescale=30000,duration=6000,width=96,height=160;
  const ftyp=box("ftyp",ascii("isom"),u32(0x200),ascii("isomiso2avc1mp41"));
  const mdat=box("mdat",...samples.map(s=>s.data));
  const mvhd=full("mvhd",0,zero(8),u32(timescale),u32(duration),u32(0x10000),
    u16(0x100),zero(10),matrix(),zero(24),u32(2));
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
  const moov=box("moov",mvhd,box("trak",tkhd,box("mdia",mdhd,hdlr,
    box("minf",vmhd,dinf,box("stbl",stsd,stts,stsc,stsz,stco,stss)))));
  // Copy to an ordinary ArrayBuffer (never shared memory).
  const output=concat(ftyp,mdat,moov);
  return Uint8Array.from(output).buffer;
}
