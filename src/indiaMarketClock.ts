/** Indian market presentation/calendar only. Original timestamps stay UTC. */
export const INDIA_TIME_ZONE='Asia/Kolkata'
const dayFormat=new Intl.DateTimeFormat('en-CA',{timeZone:INDIA_TIME_ZONE,year:'numeric',month:'2-digit',day:'2-digit'})
const stampFormat=new Intl.DateTimeFormat('en-IN',{timeZone:INDIA_TIME_ZONE,dateStyle:'medium',timeStyle:'medium',hour12:false})

export function indiaDate(atEpochMs=Date.now()):string{
  const p=Object.fromEntries(dayFormat.formatToParts(new Date(atEpochMs)).map(x=>[x.type,x.value]))
  return p.year+'-'+p.month+'-'+p.day
}
export function shiftIndiaDay(day:string,offset:number):string{
  const d=new Date(day+'T12:00:00Z')
  if(!Number.isFinite(d.getTime()))return ''
  d.setUTCDate(d.getUTCDate()+offset)
  return d.toISOString().slice(0,10)
}
export function indiaYearsAgo(years:number,atEpochMs=Date.now()):string{
  const [year,month,day]=indiaDate(atEpochMs).split('-').map(Number)
  const y=year-years
  const last=new Date(Date.UTC(y,month,0)).getUTCDate()
  return String(y).padStart(4,'0')+'-'+String(month).padStart(2,'0')+'-'+String(Math.min(day,last)).padStart(2,'0')
}
const aware=(s:string)=>/T.*(?:Z|[+-]\d{2}:\d{2})$/.test(s)
export function indiaStoredDay(s:string|null|undefined):string|null{
  if(!s||!/^\d{4}-\d{2}-\d{2}/.test(s))return null
  // Date-only values and unknown-naive source timestamps are not shifted.
  if(!aware(s))return s.slice(0,10)
  const ms=Date.parse(s)
  return Number.isFinite(ms)?indiaDate(ms):null
}
export function indiaStamp(s:string|null|undefined):string{
  if(!s)return '—'
  if(!aware(s))return s.replace('T',' ')
  const ms=Date.parse(s)
  return Number.isFinite(ms)?stampFormat.format(new Date(ms))+' IST':s
}
