import { useState } from 'react'
import type { AxiosProgressEvent } from 'axios'
import './upload-progress.css'

type Stage = { label: string; fraction?: number; speed?: number; remaining?: number }
const mb = (n:number) => (n/1048576).toFixed(1)+' MB'

function duration(seconds:number) {
  const s = Math.max(1,Math.ceil(seconds))
  return s < 60 ? s+' 秒' : Math.floor(s/60)+' 分'+(s%60 ? ' '+s%60+' 秒' : '')
}

export function useUploadProgress() {
  const [stage,set] = useState<Stage>({label:'准备上传'})
  function onUploadProgress({loaded,total,rate}:AxiosProgressEvent) {
    if (total && loaded >= total) {
      set({label:'已传输，正在保存文件和关联信息',fraction:1})
      return
    }
    set({label:'正在上传',fraction:total ? loaded/total : undefined,
      speed:rate,remaining:total && rate ? (total-loaded)/rate : undefined})
  }
  return {
    stage,
    prepare:(label:string)=>set({label}),
    config:{onUploadProgress,timeout:3600000},
  }
}

export function UploadProgress({stage,size}:{stage:Stage;size:number}) {
  const {fraction,speed,remaining,label} = stage
  return <div className="crm-transfer">
    <div role="status"><strong>{label}</strong>
      {fraction !== undefined && <b>{Math.floor(fraction*100)}%</b>}
    </div>
    <progress aria-label="文件传输进度" max={1} value={fraction}/>
    <div>
      <span>{fraction !== undefined && mb(fraction*size)+' / '}{mb(size)}</span>
      {speed && speed>0 ? <span>{speed>=104858 ? mb(speed) : Math.ceil(speed/1024)+' KB'}/s</span> : null}
      {remaining !== undefined && <span>预计还需 {duration(remaining)}</span>}
    </div>
  </div>
}
