import {useCallback, useEffect, useMemo, useRef, useState} from 'react'
import {Activity, ArrowRight, BarChart3, BookOpen, CheckCircle2, CircleAlert, Database,
  Copy, Download, FlaskConical, Heart, Layers, LoaderCircle, Play, Save, ShieldCheck, SlidersHorizontal, Trash2} from 'lucide-react'
import ResearchPlot, {type ResearchPlotData} from './ResearchPlots'
import ModelCatalogLanding, {catalogFamily} from './ModelCatalogLanding'
import ModelResultBrief from './ModelResultBrief'
import CustomModelWorkspace from './CustomModelWorkspace'
import {formatMetric} from './metricDisplay'
import {indiaDate,indiaStamp} from './indiaMarketClock'
import './model-lab.css'

type Parameter={
  key:string;type:'number'|'integer'|'select'|'symbol'|'quote';default:number|string;
  min?:number;max?:number;step?:number;options?:string[];description?:string
}
type ModelSpec={
  id:string;group:string;title:string;mode:'synthetic'|'theoretical'|'historical'|'market';
  min_observations:number;description:string;formula:string;status:string;
  implementation_status:'implemented'|string;
  evidence_type:'simulation'|'theory'|'observed_history'|'observed_quote';
  setup_steps:string[];parameters:Parameter[];chart:string
}
type Datum={id:string;label:string;has_prices:boolean;ready:boolean;source_interval_minutes?:number|null}
type LabResult={
  run_id?:string;model_id:string;title:string;group:string;mode:string;formula:string;
  generated_utc:string;params:Record<string,number|string>;source?:{
    dataset_id:string;dataset_label:string;frequency:string;observations:number;
    assets:string[];from_date:string;to_date:string;source_file:string;
    selection_rule:string;benchmark_kind:string;dataset_kind?:string;
    is_synthetic_fixture?:boolean;source_evidence?:string
  }|null;metrics:{label:string;value:string|number|null;unit:string}[];
  plots:ResearchPlotData[];table:Record<string,unknown>[];
  limitations:string[];notes:string[];calibration?:Record<string,unknown>
}
type SavedRun={id:string;model_id:string;group:string;title:string;mode:string;
  generated_utc:string;dataset_id?:string|null;observations?:number|null;figures:number}
type Readiness={dataset_id:string;frequency?:string;observed_dates?:number;
  eligible_assets_60?:number;eligible_assets_180?:number;has_prices:boolean;
  sample_start?:string;sample_end?:string;benchmark_kind?:string;warning?:string;
  available_symbols?:string[]}
type ModelSetupStep={title:string;state:'ready'|'action_required';detail:string;action_kind:string}
type ModelReadinessMatrix={
  total_models:number;implemented_models:number;math_ready:number;historical_source_ready:number;
  option_source_ready:number;input_blocked:number;dataset_label:string;
  dataset_id?:string|null;data_problem:string;
  models:{id:string;group:string;title:string;mode:string;status:string;
    implementation_status:string;implementation_ready:boolean;
    evidence_type:string;setup_steps:ModelSetupStep[];next_action_kind:string;
    source_ready:boolean;mathematics_ready:boolean;detail:string;next_action:string}[]
}
type ModelSourceOptions={
  dataset_id:string;model_id:string;dataset_label:string;source_file:string|null;
  frequency:string;minimum:number;preferred_with_buffer:number;
  synthetic_fixture:boolean;eligible_count:number;selection_is_explicit:boolean;
  candidates:{ticker:string;display_name?:string;returns:number;runnable:boolean;
    extendable?:boolean;missing_to_target?:number;missing_minimum?:number;
    from_date?:string|null;to_date?:string|null;reason:string}[];
  candidate_count?:number;extendable_count?:number;recommended_ticker?:string|null;
  auto_download_supported?:boolean;
  tri:{runnable:boolean;returns:number;reason:string;index_name?:string}
}
type RecordedChainSummary={captured_at:string;expiry:string;received_ist:string;
  received_during_scheduled_nse_hours:boolean;
  original_contracts:number;valid_contracts:number;
  snapshot_sha256:string;expiry_time_is_assumed:boolean}
type MarketQuoteSnapshot={id:string;dataset_id:string;captured_at:string;source_sha256:string;
  contracts:{provider:string;underlying:string;strike:number;option_type:string;
    captured_at:string;expiry_at:string;row_index:number;bid:number;ask:number;quote_age_days:number}[]}
type DataPlan={model_id:string;mode:string;status:string;runnable:boolean;min_returns:number;target_returns:number;
  buffer_returns:number;common_returns?:number|null;assets_requested:number;assets_found?:number;
  missing_minimum?:number|null;missing_to_target?:number|null;can_download?:boolean;
  selected_ticker?:string;suggested_ticker?:string|null;shared_ticker?:string;
  available_price_dates?:number;download_explanation?:string;
  suggested_start?:string;suggested_end_exclusive?:string;message:string;
  estimated_calendar_weekdays?:number;estimated_max_instrument_day_requests?:number;
  request_scope_note?:string;cached_instrument_calendar_days?:number;
  missing_instrument_calendar_days?:number;missing_uncovered_windows?:number;
  estimated_vendor_daily_requests?:number;
  next_action?:{kind:string;label:string;detail:string}}
type ExtensionJob={id:string;status:string;kind:string;percent?:number;stage?:string;cancellable?:boolean;
   requested_model_id?:string;
  error?:string;result?:{dataset_id?:string;status:string;message:string;after?:DataPlan;
    selected_ticker?:string;original_ticker?:string;buffer_complete?:boolean;
    missing_to_target?:number;actual_returns?:number;target_returns?:number;
    run_id?:string|null}}
type ConfigRecord={id:string;title:string;payload:{model_id?:string;dataset_id?:string;params?:Record<string,number|string>};
  favorite:boolean;tags:string[]}
type Props={
  section:'mathematics'|'models';
  datasets:Datum[];
  selectedDataset:string;
  onSelectDataset:(id:string)=>void;
  onOpenGuide:()=>void;
  onDataChanged?:()=>void;
  onOpenWorkspace?:()=>void;
  onOpenResults?:(runId?:string)=>void;
  onOpenData?:()=>void;
  preferredModelId?:string;
  onRunSaved?:(runId:string)=>void;enableCustomModels?:boolean
}
type ResultView='configure'|'figures'|'numbers'|'method'
const SECTIONS=['Stochastic Processes','Volatility & Econometrics','Derivatives & Options',
  'Portfolio Optimization','Tail Risk & Inference','3D Visual Laboratory']
const MODE_LABELS:Record<ModelSpec['mode'],string>={
  synthetic:'SIMULATED SCENARIOS',theoretical:'THEORETICAL CALCULATION',
  historical:'OBSERVED HISTORY REQUIRED',market:'ORIGINAL OPTION QUOTE REQUIRED'
}
const MODEL_BADGE:Record<ModelSpec['mode'],string>={
  synthetic:'No live prices needed',theoretical:'No live prices needed',
  historical:'Needs actual stock returns',market:'Needs an original option contract'
}
const MARKET_PAIRS=[
  {base:'gbm',market:'gbm_fit',label:'Fit to historical data (train / test)'},
  {base:'ou',market:'ou_fit',label:'Fit from historical daily volatility'},
  {base:'merton',market:'merton_fit',label:'Fit historical jump proxy'},
  {base:'heston',market:'heston_proxy',label:'Historical variance proxy (not option calibration)'},
  {base:'black_scholes',market:'black_scholes_quote',label:'Use observed option bid/ask'},
  {base:'binomial',market:'binomial_quote',label:'Use observed option bid/ask'},
  {base:'implied_vol',market:'implied_vol_quote',label:'Calculate from actual quoted premium'},
  {base:'mc_option',market:'mc_option_quote',label:'Use real quote + simulated payoff'},
  {base:'option_surface',market:'option_surface_quote',label:'Anchor scenarios to observed quote'},
] as const
const valueText=(value:unknown)=>{
  if(value===null||value===undefined)return 'Unavailable'
  if(typeof value==='number')return Number.isFinite(value)
    ?value.toLocaleString('en-US',{maximumFractionDigits:6}):'Unavailable'
  return String(value)
}
const errorText=async(response:Response)=>{
  try{
    const json:unknown=await response.json()
    if(json&&typeof json==='object'&&'detail' in json){
      const detail=(json as {detail:unknown}).detail
      return typeof detail==='string'?detail:JSON.stringify(detail)
    }
  }catch{/* API returned a non-JSON error */}
  return 'Research backend returned HTTP '+response.status
}
async function getJSON<T>(path:string):Promise<T>{
  const response=await fetch('/api'+path,{credentials:'same-origin'})
  if(!response.ok)throw new Error(await errorText(response))
  return response.json() as Promise<T>
}
function exportResult(modelId:string,result:LabResult,format:'json'|'csv'){
  let content:string,mime:string
  if(format==='json'){
    content=JSON.stringify(result,null,2);mime='application/json'
  }else{
    const escape=(value:unknown)=>'"'+String(value??'').replaceAll('"','""')+'"'
    const keys=[...new Set(result.table.flatMap(row=>Object.keys(row)))]
    const rows:Record<string,unknown>[]=result.table.length?result.table:result.metrics.map(m=>({
      metric:m.label,value:m.value,unit:m.unit
    }))
    const headers=keys.length?keys:['metric','value','unit']
    content=[headers.map(escape).join(','),...rows.map(row=>headers.map(k=>escape(row[k])).join(','))].join('\n')
    mime='text/csv'
  }
  const url=URL.createObjectURL(new Blob([content],{type:mime}))
  const link=document.createElement('a')
  link.href=url;link.download='quantlab_'+modelId+'_'+indiaDate()+'.'+format
  document.body.appendChild(link);link.click();link.remove()
  URL.revokeObjectURL(url)
}
export default function ModelLaboratory({section,datasets,selectedDataset,onSelectDataset,
  onOpenGuide,onDataChanged,onOpenWorkspace,onOpenResults,onOpenData,preferredModelId,onRunSaved,enableCustomModels=false}:Props){
  const [catalogScreen,setCatalogScreen]=useState<'catalog'|'detail'|'custom'>('catalog')
  const [customScript,setCustomScript]=useState('')
  const [aboutOpen,setAboutOpen]=useState(false)
  const [inputsOpen,setInputsOpen]=useState(false)
  const [showExtraParams,setShowExtraParams]=useState(false)
  const [presetsOpen,setPresetsOpen]=useState(false)
  const [modelSearch,setModelSearch]=useState('')
  const [modelFilter,setModelFilter]=useState<'all'|'data'|'math'>('all')
  const [quoteSearch,setQuoteSearch]=useState('')
  const [sourceChoices,setSourceChoices]=useState<ModelSourceOptions|null>(null)
  const [sourceChoiceError,setSourceChoiceError]=useState('')
  const [sourceChoiceLoading,setSourceChoiceLoading]=useState(false)
  const [matrix,setMatrix]=useState<ModelReadinessMatrix|null>(null)
  const [matrixError,setMatrixError]=useState<string|null>(null)
  const [matrixLoading,setMatrixLoading]=useState(false)
  const [quoteSnapshots,setQuoteSnapshots]=useState<MarketQuoteSnapshot[]>([])
  const [recordedChains,setRecordedChains]=useState<RecordedChainSummary[]>([])
  const [recordedChainSha,setRecordedChainSha]=useState('')
  const [recordedLoading,setRecordedLoading]=useState(false)
  const [recordedError,setRecordedError]=useState('')
  const [recordedMessage,setRecordedMessage]=useState('')
  const [quoteFile,setQuoteFile]=useState<File|null>(null)
  const [quoteConfirmed,setQuoteConfirmed]=useState(false)
  const [quoteLoading,setQuoteLoading]=useState(false)
  const [quoteError,setQuoteError]=useState('')
  const [quoteMessage,setQuoteMessage]=useState('')
  const [dhanUnderlying,setDhanUnderlying]=useState<'NIFTY50'|'BANKNIFTY'>('NIFTY50')
  const [dhanQuoteJob,setDhanQuoteJob]=useState<{
    id:string;status:string;error?:string;
    result?:{id:string;contracts:number;expiry:string;warning:string}
  }|null>(null)
  const [dhanQuoteMessage,setDhanQuoteMessage]=useState('')
  const [dhanQuoteError,setDhanQuoteError]=useState('')
  const [catalog,setCatalog]=useState<ModelSpec[]>([])
  const [catalogError,setCatalogError]=useState<string|null>(null)
  const [group,setGroup]=useState(section==='mathematics'?SECTIONS[0]:SECTIONS[3])
  const [modelId,setModelId]=useState(section==='mathematics'?'gbm':'min_variance')
  const [params,setParams]=useState<Record<string,number|string>>({})
  const [view,setView]=useState<ResultView>('configure')
  const [readiness,setReadiness]=useState<Readiness|null>(null)
  const [readinessError,setReadinessError]=useState<string|null>(null)
  const [result,setResult]=useState<LabResult|null>(null)
  const [error,setError]=useState<string|null>(null)
  const [working,setWorking]=useState(false)
  const [savedRuns,setSavedRuns]=useState<SavedRun[]>([])
  const [configs,setConfigs]=useState<ConfigRecord[]>([])
  const [notebooks,setNotebooks]=useState<{id:string;title:string}[]>([])
  const [notebookTarget,setNotebookTarget]=useState('')
  const [configMessage,setConfigMessage]=useState<string|null>(null)
  const [configBusy,setConfigBusy]=useState(false)
  const pendingPreset=useRef<{model_id:string;params:Record<string,number|string>}|null>(null)
  const refreshConfigs=useCallback(()=>getJSON<{records:ConfigRecord[]}>(
    '/workspace/records?kind=configuration')
      .then(r=>setConfigs(r.records)).catch(()=>setConfigs([])),[])
  useEffect(()=>{void refreshConfigs()},[refreshConfigs])
  useEffect(()=>{
    void getJSON<{records:{id:string;title:string}[]}>('/workspace/records?kind=notebook')
      .then(r=>setNotebooks(r.records)).catch(()=>setNotebooks([]))
  },[])
  const addRunToNotebook=async()=>{
    if(!result?.run_id||!notebookTarget)return
    setConfigBusy(true)
    try{
      const r=await fetch('/api/workspace/notebooks/'+encodeURIComponent(notebookTarget)+'/attach',{
        method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({kind:'run',source_id:result.run_id})})
      if(!r.ok)throw new Error(await errorText(r))
      setConfigMessage('Model run attached to the selected report notebook')
    }catch(e){setConfigMessage(e instanceof Error?e.message:String(e))}
    finally{setConfigBusy(false)}
  }

  const [dataPlan,setDataPlan]=useState<DataPlan|null>(null)
  const [planError,setPlanError]=useState<string|null>(null)
  const [planLoading,setPlanLoading]=useState(false)
  const refreshMatrix=useCallback(async()=>{
    setMatrixLoading(true);setMatrixError(null)
    try{
      const query=selectedDataset?'?dataset_id='+encodeURIComponent(selectedDataset):''
      const result=await getJSON<ModelReadinessMatrix>('/lab/model-readiness'+query)
      setMatrix(result)
    }catch(e){setMatrixError(e instanceof Error?e.message:String(e))}
    finally{setMatrixLoading(false)}
  },[selectedDataset])
  useEffect(()=>{void refreshMatrix()},[refreshMatrix])
  const refreshQuotes=useCallback(async()=>{
    if(!selectedDataset){setQuoteSnapshots([]);return}
    try{
      const data=await getJSON<{snapshots:MarketQuoteSnapshot[]}>(
        '/lab/option-quotes?dataset_id='+encodeURIComponent(selectedDataset))
      setQuoteSnapshots(data.snapshots)
    }catch(e){setQuoteError(e instanceof Error?e.message:String(e))}
  },[selectedDataset])
  useEffect(()=>{setQuoteError('');setQuoteMessage('');setQuoteFile(null)
    void refreshQuotes()},[refreshQuotes])
  const refreshRecordedChains=useCallback(async()=>{
    if(selectedDataset!=='dhan_shared'){setRecordedChains([]);setRecordedChainSha('');return}
    try{
      const data=await getJSON<{
        snapshots:RecordedChainSummary[];
        recommended_snapshot_sha256:string|null
      }>('/lab/option-quotes/recorded-chains')
      setRecordedChains(data.snapshots)
      setRecordedChainSha(previous=>data.snapshots.some(
        snap=>snap.snapshot_sha256===previous)?previous:
        data.recommended_snapshot_sha256||data.snapshots[0]?.snapshot_sha256||'')
    }catch(e){
      setRecordedError(e instanceof Error?e.message:String(e))
    }
  },[selectedDataset])
  useEffect(()=>{void refreshRecordedChains()},[refreshRecordedChains])
  const reuseRecordedChain=async()=>{
    if(!selectedDataset||selectedDataset!=='dhan_shared'||!recordedChainSha||recordedLoading)return
    setRecordedError('');setRecordedMessage('');setRecordedLoading(true)
    try{
      const response=await fetch('/api/lab/option-quotes/use-recorded',{
        method:'POST',credentials:'same-origin',
        headers:{'Content-Type':'application/json'},
        body:JSON.stringify({dataset_id:selectedDataset,
          snapshot_sha256:recordedChainSha,confirm_reuse:true})})
      if(!response.ok)throw new Error(await errorText(response))
      const result=await response.json() as {
        id:string;contracts:number;reused_existing:boolean;warning:string}
      setParams(prev=>({...prev,quote:result.id+':0'}))
      setRecordedMessage(result.contracts+' source-checked recorded contracts '+
        (result.reused_existing?'reused':'imported')+'. '+result.warning)
      await refreshQuotes();void refreshMatrix()
    }catch(e){setRecordedError(e instanceof Error?e.message:String(e))}
    finally{setRecordedLoading(false)}
  }
  const fetchDhanOptionChain=async()=>{
    if(!selectedDataset||quoteLoading||dhanQuoteJob&&['queued','running'].includes(dhanQuoteJob.status))return
    setDhanQuoteError('');setDhanQuoteMessage('')
    try{
      const response=await fetch('/api/lab/option-quotes/dhan',{
        method:'POST',credentials:'same-origin',
        headers:{'Content-Type':'application/json'},
        body:JSON.stringify({dataset_id:selectedDataset,
          underlying:dhanUnderlying,confirm_readonly:true})})
      if(!response.ok)throw new Error(await errorText(response))
      const job=await response.json() as {job_id:string;status:string}
      setDhanQuoteJob({id:job.job_id,status:job.status})
      setDhanQuoteMessage('Authorized read-only Dhan option-chain request queued. No orders will be submitted.')
    }catch(e){setDhanQuoteError(e instanceof Error?e.message:String(e))}
  }
  useEffect(()=>{
    if(!dhanQuoteJob||!['queued','running'].includes(dhanQuoteJob.status))return
    let active=true
    const timer=window.setTimeout(()=>{
      void getJSON<{status:string;error?:string;
        result?:{id:string;contracts:number;expiry:string;warning:string}}>('/jobs/'+
          encodeURIComponent(dhanQuoteJob.id)).then(job=>{
        if(!active)return
        setDhanQuoteJob(prev=>prev?{...prev,...job}:null)
        if(job.status==='complete'&&job.result){
          setDhanQuoteMessage(job.result.contracts+' actual Dhan quote contracts captured for expiry '+
            job.result.expiry+'. '+job.result.warning)
          setParams(prev=>({...prev,quote:job.result!.id+':0'}))
          void refreshQuotes()
          void refreshMatrix()
        }
        if(job.status==='error')setDhanQuoteError(job.error||'Dhan option-chain read failed.')
      }).catch(e=>{if(active)setDhanQuoteError(e instanceof Error?e.message:String(e))})
    },1400)
    return()=>{active=false;window.clearTimeout(timer)}
  },[dhanQuoteJob,refreshQuotes,refreshMatrix])
  const uploadOptionQuotes=async()=>{
    if(!quoteFile||!selectedDataset||!quoteConfirmed||quoteLoading)return
    setQuoteLoading(true);setQuoteError('');setQuoteMessage('')
    try{
      const form=new FormData()
      form.append('dataset_id',selectedDataset)
      form.append('file',quoteFile)
      form.append('confirm_original_quote','true')
      const response=await fetch('/api/lab/option-quotes/import',{
        method:'POST',credentials:'same-origin',body:form})
      if(!response.ok)throw new Error(await errorText(response))
      const created=await response.json() as {id:string;contracts:unknown[];warning:string}
      setQuoteMessage('Original source snapshot saved. '+created.warning)
      setQuoteFile(null);setQuoteConfirmed(false)
      setParams(prev=>({...prev,quote:created.id+':0'}))
      await refreshQuotes()
      void refreshMatrix()
    }catch(e){setQuoteError(e instanceof Error?e.message:String(e))}
    finally{setQuoteLoading(false)}
  }
  const [extensionJob,setExtensionJob]=useState<ExtensionJob|null>(null)
  const [extensionMessage,setExtensionMessage]=useState<string|null>(null)
  const [extensionError,setExtensionError]=useState<string|null>(null)
  const [stockSearch,setStockSearch]=useState('')
  const [refreshHistory,setRefreshHistory]=useState(0)
  const refreshSaved=useCallback(()=>getJSON<{runs:SavedRun[]}>('/lab/runs')
    .then(data=>setSavedRuns(data.runs)).catch(()=>setSavedRuns([])),[])
  useEffect(()=>{void refreshSaved()},[refreshSaved])
  useEffect(()=>{
    let active=true
    getJSON<{models:ModelSpec[]}>('/lab/catalog').then(data=>{
      if(!active)return
      setCatalog(data.models)
      let target:string|null=null
      try{target=window.localStorage.getItem('ql-target-model')}catch{}
      const requested=data.models.find(m=>m.id===target)
      if(requested){
        setGroup(requested.group)
        setModelId(requested.id)
        setCatalogScreen('detail')
        setResult(null);setView('configure')
        try{window.localStorage.removeItem('ql-target-model')}catch{}
      }
    }).catch(e=>{if(active)setCatalogError(e instanceof Error?e.message:String(e))})
    return()=>{active=false}
  },[])
  useEffect(()=>{
    const next=section==='mathematics'?SECTIONS[0]:SECTIONS[3]
    setGroup(next)
    setCatalogScreen('catalog')
    setModelId(section==='mathematics'?'gbm':'min_variance')
    setResult(null);setError(null);setView('configure')
  },[section])
  // Guided Research uses the same registered parameters and readiness controls.
  useEffect(()=>{
    if(!preferredModelId||!catalog.length)return
    const requested=catalog.find(m=>m.id===preferredModelId)
    if(requested){
      setGroup(requested.group);setModelId(requested.id)
      setCatalogScreen('detail')
      setModelFilter('all');setModelSearch('')
    }
  },[preferredModelId,catalog])
  const groupModels=catalog.filter(spec=>spec.group===group
    &&(modelFilter==='all'||(modelFilter==='data'
      ?['historical','market'].includes(spec.mode)
      :['theoretical','synthetic'].includes(spec.mode)))
    &&(spec.title+' '+spec.description+' '+spec.id).toLowerCase().includes(modelSearch.trim().toLowerCase()))
  const selected=catalog.find(spec=>spec.id===modelId)
  const selectedReadiness=matrix?.models.find(m=>m.id===selected?.id)
  const modelPair=MARKET_PAIRS.find(pair=>pair.base===selected?.id||pair.market===selected?.id)
  const matchedStocks=sourceChoices?.candidates.filter(candidate=>
    (candidate.display_name||candidate.ticker).toLowerCase().includes(stockSearch.trim().toLowerCase())
    ||candidate.ticker.toLowerCase().includes(stockSearch.trim().toLowerCase()))||[]
  const recommendedStock=sourceChoices?.candidates.find(candidate=>
    candidate.ticker===sourceChoices.recommended_ticker)
  const singleSeries=!!selected&&['gbm_fit','ou_fit','merton_fit','heston_proxy'].includes(selected.id)
  const quoteRefs=quoteSnapshots.flatMap(snapshot=>snapshot.contracts.map(contract=>({
    value:snapshot.id+':'+contract.row_index,
    label:contract.provider+' · '+contract.underlying+' '+contract.strike+' '+contract.option_type+
      ' · '+contract.expiry_at.slice(0,10)+' · bid '+contract.bid+' / ask '+contract.ask+
      ' · captured '+contract.captured_at.slice(0,16).replace('T',' ')
  })))
  const shownQuoteRefs=quoteRefs.filter(item=>
    item.value===String(params.quote||'')||
    item.label.toLowerCase().includes(quoteSearch.trim().toLowerCase())).slice(0,150)
  const defaultParams=useCallback((spec:ModelSpec)=>Object.fromEntries(
    spec.parameters.map(p=>[p.key,p.default])
  ),[])
  useEffect(()=>{
    if(!selected)return
    const preset=pendingPreset.current
    pendingPreset.current=null
    if(preset&&preset.model_id===selected.id){setParams({...preset.params});return}
    let draft:Record<string,number|string>|null=null
    try{const raw=window.localStorage.getItem('ql-model-draft-'+selected.id)
      if(raw)draft=JSON.parse(raw) as Record<string,number|string>}catch{/* no prior draft */}
    const validKeys=new Set(selected.parameters.map(x=>x.key))
    if(draft&&Object.keys(draft).every(key=>validKeys.has(key)))
      setParams({...defaultParams(selected),...draft})
    else setParams(result?.model_id===selected.id?{...result.params}:defaultParams(selected))
  },[selected?.id,defaultParams])
  useEffect(()=>{
    if(!selected||!Object.keys(params).length)return
    try{window.localStorage.setItem('ql-model-draft-'+selected.id,JSON.stringify(params))}
    catch{/* browser may restrict persistent storage */}
  },[selected?.id,params])
  const applyConfig=(entry:ConfigRecord)=>{
    const modelId=entry.payload.model_id
    const model=catalog.find(m=>m.id===modelId)
    if(!model||!entry.payload.params){setConfigMessage('Saved model is no longer registered');return}
    const preset={model_id:model.id,params:entry.payload.params}
    pendingPreset.current=preset
    if(entry.payload.dataset_id&&datasets.some(d=>d.id===entry.payload.dataset_id))
      onSelectDataset(entry.payload.dataset_id)
    setGroup(model.group)
    setResult(null);setError(null);setView('configure')
    if(model.id===selected?.id){setParams({...preset.params});pendingPreset.current=null}
    else setModelId(model.id)
    setConfigMessage('Loaded '+entry.title)
  }
  const storeConfig=async(copy?:ConfigRecord)=>{
    if(!selected||configBusy)return
    const title=copy?copy.title+' (copy)':window.prompt('Name your reusable model configuration',selected.title+' — baseline')
    if(!title?.trim())return
    setConfigBusy(true);setConfigMessage(null)
    try{
      const body={kind:'configuration',title:title.trim(),
        payload:copy?copy.payload:{model_id:selected.id,dataset_id:selectedDataset,params},
        tags:['model-configuration']}
      const response=await fetch('/api/workspace/records',{method:'POST',
        headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})
      if(!response.ok)throw new Error(await errorText(response))
      await refreshConfigs();setConfigMessage('Configuration saved to Research Workspace')
    }catch(e){setConfigMessage(e instanceof Error?e.message:String(e))}
    finally{setConfigBusy(false)}
  }
  const configAction=async(entry:ConfigRecord,action:'trash'|'favorite'|'unfavorite')=>{
    setConfigBusy(true)
    try{
      const response=await fetch('/api/workspace/records/'+entry.id+'/action',{
        method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({action})})
      if(!response.ok)throw new Error(await errorText(response))
      await refreshConfigs();setConfigMessage('Saved configuration updated')
    }catch(e){setConfigMessage(e instanceof Error?e.message:String(e))}
    finally{setConfigBusy(false)}
  }

  useEffect(()=>{
    setReadiness(null);setReadinessError(null)
    if(!selectedDataset)return
    let active=true
    getJSON<Readiness>('/lab/readiness?dataset_id='+encodeURIComponent(selectedDataset))
      .then(r=>{if(active)setReadiness(r)})
      .catch(e=>{if(active)setReadinessError(e instanceof Error?e.message:String(e))})
    return()=>{active=false}
  },[selectedDataset])
  const changeGroup=(next:string)=>{
    setGroup(next)
    setModelSearch('');setModelFilter('all')
    const first=catalog.find(spec=>spec.group===next)
    setModelId(first?.id||'')
    setResult(null);setError(null);setView('configure')
  }
  const changeModel=(id:string)=>{
    setModelId(id);setModelSearch('');setModelFilter('all');setResult(null);setError(null);setView('configure')
    setCatalogScreen('detail');setInputsOpen(false);setShowExtraParams(false);setPresetsOpen(false)
    window.scrollTo({top:0,behavior:'auto'})
  }
  const observedNeeded=selected?.mode==='historical'||selected?.mode==='market'
  // The shared source is a logical library, not another user-created dataset.
  // Never switch an explicitly chosen source or select a ticker without consent.
  useEffect(()=>{
    if(selectedDataset)return
    if(datasets.some(d=>d.id==='dhan_shared'&&d.has_prices))
      onSelectDataset('dhan_shared')
  },[selectedDataset,datasets,onSelectDataset])
  useEffect(()=>{
    setSourceChoices(null);setSourceChoiceError('')
    if(!singleSeries||!selectedDataset||!selected)return
    let active=true
    setSourceChoiceLoading(true)
    getJSON<ModelSourceOptions>('/lab/model-inputs?dataset_id='+
      encodeURIComponent(selectedDataset)+'&model_id='+encodeURIComponent(selected.id))
      .then(choices=>{if(active)setSourceChoices(choices)})
      .catch(err=>{if(active)setSourceChoiceError(err instanceof Error?err.message:String(err))})
      .finally(()=>{if(active)setSourceChoiceLoading(false)})
    return()=>{active=false}
  },[singleSeries,selectedDataset,selected?.id,refreshHistory])
  const syntheticHistory=selected?.mode==='historical'&&selectedDataset==='synthetic'
  const min=selected?.min_observations||0
  const requestedAssets=Number(params.assets??8)
  const requestedWindow=Number(params.train_window??60)
  useEffect(()=>{
    setDataPlan(null);setPlanError(null)
    if(!selected||!['historical','market'].includes(selected.mode)||!selectedDataset)return
    let active=true
    setPlanLoading(true)
    const query=new URLSearchParams({model_id:selected.id,dataset_id:selectedDataset,
      assets:String(requestedAssets),train_window:String(requestedWindow)})
    if(['gbm_fit','ou_fit','merton_fit','heston_proxy'].includes(selected.id)){
      query.set('target',String(params.target||(selected.id==='gbm_fit'?'benchmark_tri':'stock')))
      query.set('ticker',String(params.ticker||''))
    }
    if(selected.mode==='market')query.set('quote',String(params.quote||''))
    getJSON<DataPlan>('/lab/data-requirements?'+query.toString())
      .then(plan=>{if(active)setDataPlan(plan)})
      .catch(e=>{if(active)setPlanError(e instanceof Error?e.message:String(e))})
      .finally(()=>{if(active)setPlanLoading(false)})
    return()=>{active=false}
  },[selected?.id,selected?.mode,selectedDataset,requestedAssets,requestedWindow,extensionJob?.status,params.target,params.ticker,params.quote,refreshHistory])
  useEffect(()=>{
    if(!extensionJob||!['queued','running'].includes(extensionJob.status))return
    let active=true
    const timer=window.setTimeout(()=>{
      void getJSON<ExtensionJob>('/jobs/'+encodeURIComponent(extensionJob.id))
        .then(next=>{
          if(!active)return
          setExtensionJob(previous=>({...next,
            requested_model_id:previous?.requested_model_id||extensionJob.requested_model_id}))
          const sameModel=selected?.id===extensionJob.requested_model_id
          if(next.status==='complete'){
            const response=next.result
            setExtensionMessage(response?.message??'Shared history preparation completed.')
            // The original prepared batch remains immutable. Shared prices
            // use the broker security ID as the ticker. Keep the EXACT
            // chosen instrument in sync after switching datasets.
            if(response?.selected_ticker&&sameModel)
              setParams(prev=>({...prev,ticker:response.selected_ticker!,target:'stock'}))
            if(response?.dataset_id){
              onDataChanged?.()
              if(sameModel)onSelectDataset(response.dataset_id)
            }
            setRefreshHistory(n=>n+1)
            void refreshMatrix()
            // The explicit primary action can request download + run as one
            // background job. Open the exact saved result, not a stale setup
            // parameter snapshot, after the Python model has finished.
            if(response?.run_id){
              void refreshSaved()
              onRunSaved?.(response.run_id)
              if(sameModel)onOpenResults?.(response.run_id)
            }
          }
          if(next.status==='error')setExtensionError(next.error||'Historical download failed.')
          if(next.status==='cancelled')setExtensionError('Historical download cancelled.')
        })
        .catch(e=>{if(active)setExtensionError(e instanceof Error?e.message:String(e))})
    },1250)
    return()=>{active=false;window.clearTimeout(timer)}
  },[extensionJob,selected?.id,onSelectDataset,onDataChanged,refreshMatrix,refreshSaved,onRunSaved,onOpenResults])
  const extendHistory=async(recommendedTicker?:string,runAfterDownload=false)=>{
    if(!selected||!selectedDataset||
      (extensionJob&&['queued','running'].includes(extensionJob.status)))return
    // A direct click on "Complete recommended [TICKER]" is an explicit
    // source selection, not silent asset replacement.
    const requestParams=recommendedTicker?
      {...params,target:'stock',ticker:recommendedTicker}:params
    if(!recommendedTicker&&!dataPlan?.can_download)return
    if(recommendedTicker)setParams(requestParams)
    setExtensionError(null);setExtensionMessage(null)
    try{
      const reply=await fetch('/api/lab/data-requirements/extend',{
        method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({model_id:selected.id,dataset_id:selectedDataset,
          params:requestParams,confirm_download:true,
          run_after_download:runAfterDownload})})
      if(!reply.ok)throw new Error(await errorText(reply))
      const job=await reply.json() as {job_id:string;status:string}
      setExtensionJob({id:job.job_id,requested_model_id:selected.id,
        kind:runAfterDownload?'lab_shared_data_extension_and_run':'lab_shared_data_extension',
        status:job.status,stage:'Using cached candles before missing Dhan requests',percent:0})
    }catch(e){setExtensionError(e instanceof Error?e.message:String(e))}
  }
  const cancelExtension=async()=>{
    if(!extensionJob||!['queued','running'].includes(extensionJob.status))return
    try{
      const reply=await fetch('/api/workspace/jobs/'+encodeURIComponent(extensionJob.id)+'/cancel',{
        method:'POST',credentials:'same-origin'})
      if(!reply.ok)throw new Error(await errorText(reply))
      const next=await reply.json() as ExtensionJob
      setExtensionJob(next)
      if(next.status==='cancelled')setExtensionError('Historical download cancelled safely; downloaded source windows remain cached.')
    }catch(e){setExtensionError(e instanceof Error?e.message:String(e))}
  }
  const insufficient=!!observedNeeded&&(
    !selectedDataset||planLoading||!!planError||
    (dataPlan? !dataPlan.runnable :
      readiness?.has_prices===false||(readiness?.observed_dates!==undefined&&readiness.observed_dates<=min))
  )
  const run=async()=>{
    if(!selected||working)return
    setError(null);setResult(null);setWorking(true)
    try{
      const response=await fetch('/api/lab/run',{
        method:'POST',credentials:'same-origin',
        headers:{'Content-Type':'application/json'},
        body:JSON.stringify({model_id:selected.id,
          dataset_id:observedNeeded?selectedDataset:null,params}),
      })
      if(!response.ok)throw new Error(await errorText(response))
      const data=await response.json() as LabResult
      setResult(data);setView('numbers')
      void refreshSaved()
      if(data.run_id){
        onRunSaved?.(data.run_id)
        onOpenResults?.(data.run_id)
      }
    }catch(e){setError(e instanceof Error?e.message:String(e));setView('configure')}
    finally{setWorking(false)}
  }
  const reopen=async(run:SavedRun)=>{
    setError(null);setWorking(true)
    try{
      const data=await getJSON<LabResult>('/lab/runs/'+encodeURIComponent(run.id))
      setGroup(run.group);setModelId(run.model_id)
      setParams({...data.params})
      if(data.source?.dataset_id&&datasets.some(d=>d.id===data.source?.dataset_id)){
        onSelectDataset(data.source.dataset_id)
      }
      setResult(data);setView('numbers');setCatalogScreen('detail')
    }catch(e){setError(e instanceof Error?e.message:String(e))}
    finally{setWorking(false)}
  }
  const resultReady=Boolean(result&&result.model_id===selected?.id)
  const setupStepReady=(step:ModelSetupStep):boolean=>{
    if(step.action_kind==='select_dataset')return Boolean(selectedDataset&&readiness?.has_prices!==false)
    if(step.action_kind==='select_stock')return Boolean(
      singleSeries&&((params.target==='benchmark_tri'&&sourceChoices?.tri.runnable)||
        (params.target==='stock'&&params.ticker&&sourceChoices?.candidates.some(
          c=>c.ticker===params.ticker))))
    if(step.action_kind==='configure_assets')return Boolean(
      dataPlan&&dataPlan.assets_found!==undefined&&dataPlan.assets_found>=requestedAssets)
    if(step.action_kind==='get_history')return Boolean(dataPlan?.runnable)
    if(step.action_kind==='option_quotes')return quoteRefs.length>0
    if(step.action_kind==='select_quote')return quoteRefs.some(q=>q.value===params.quote)
    if(step.action_kind==='open_model')return step.title==='Run and inspect result'?
      resultReady:step.state==='ready'
    if(step.action_kind==='run_math'&&step.title.includes('Generate'))return resultReady
    return step.state==='ready'
  }
  const setupSteps=selectedReadiness?.setup_steps||[]
  const nextAction=(!selected||resultReady)?'review':
    !observedNeeded?'run_math':
    !selectedDataset?'select_dataset':
    selected.mode==='market'&&!quoteRefs.some(q=>q.value===params.quote)?
      (quoteRefs.length?'select_quote':'option_quotes'):
    singleSeries&&params.target==='stock'&&!params.ticker?'select_stock':
    singleSeries&&params.target==='benchmark_tri'&&!sourceChoices?.tri.runnable?
      'data_library':
    planLoading?'review':
    dataPlan?.can_download&&!dataPlan.runnable?'get_history':
    dataPlan?.runnable?'run':
    (dataPlan?.next_action?.kind||selectedReadiness?.next_action_kind||'data_library')
  const performModelStep=(kind:string)=>{
    setView('configure')
    const focus=(query:string)=>{
      window.setTimeout(()=>{
        const target=document.querySelector<HTMLElement>(query)
        target?.scrollIntoView({behavior:'smooth',block:'center'})
        target?.focus()
      },60)
    }
    if(kind==='run_math'||kind==='run'||(kind==='open_model'&&!insufficient)){
      if(!insufficient)void run()
    }else if(kind==='select_stock'){
      setInputsOpen(true)
      if(singleSeries&&params.target==='benchmark_tri')
        setParams(prev=>({...prev,target:'stock',ticker:''}))
      focus('[aria-label="Select a stock to run or complete"]')
    }else if(kind==='select_quote'){
      setInputsOpen(true)
      focus('[aria-label="Select an original option quote contract"]')
    }else if(kind==='option_quotes'){
      if(!selectedDataset){onOpenData?.();return}
      setInputsOpen(true)
      focus('[aria-label="Import original provider option quotes"]')
    }else if(kind==='select_dataset'){
      setInputsOpen(true)
      if(!datasets.length){onOpenData?.();return}
      focus('[aria-label="Model laboratory source dataset"]')
    }else if(kind==='get_history'){
      if(dataPlan?.can_download)void extendHistory()
      else onOpenData?.()
    }else if(kind==='data_library'||kind==='acquisition'){
      onOpenData?.()
    }else if(kind==='configure_assets'){
      focus('[aria-label="Model parameter: assets"]')
    }else{
      focus('#ql-experiment-setup')
    }
  }
  const actionText=(kind:string)=>{
    if(kind==='run_math'||kind==='run')return 'Run model now'
    if(kind==='select_stock')return 'Choose exact stock'
    if(kind==='select_quote')return 'Choose saved contract'
    if(kind==='option_quotes')return 'Get original option quotes'
    if(kind==='select_dataset')return 'Choose market data'
    if(kind==='get_history')return 'Complete historical data (+20%)'
    if(kind==='data_library'||kind==='acquisition')return 'Resolve original data'
    if(kind==='configure_assets')return 'Configure asset count'
    return 'Open model setup'
  }
  const workflowInstruction=result&&result.model_id===selected?.id?
    'Your run is saved. Inspect the diagnostic comparison and export any figure.':
    !selected?'Choose a mathematical model.':
    !observedNeeded?'Parameters are ready; click Run selected model to compute.':
    !selectedDataset?'No original dataset is available. Open Market Library to acquire the required stock or quote source.':
    selected.mode==='market'&&!params.quote?
      'Fetch a read-only Dhan option chain or import original option quotes, then choose a contract.':
    singleSeries&&params.target==='stock'&&!params.ticker?
      'Choose an existing stock, even if it is short on history. Or click Complete recommended stock to fetch its missing dates.':
    planLoading?'Checking the exact input requirements…':
    dataPlan&&!dataPlan.runnable?
      dataPlan.message:
    'The selected inputs pass preflight. Run the model and inspect its computed diagnostics.'
  const workflowStage=!selected?1:
    result&&result.model_id===selected.id?4:
    observedNeeded&&(!selectedDataset||!!insufficient)?2:3
  const dataHint=useMemo(()=>{
    if(!observedNeeded)return 'Mathematical engine ready. Inputs are assumptions; any simulated paths are artificial.'
    if(selected?.mode==='market')return 'Use a saved original option bid/ask and expiry; option model outputs remain theoretical valuations.'
    if(!selectedDataset)return 'The shared Market Data Library is empty. Acquire the required original source before running this model.'
    if(singleSeries&&params.target==='stock'&&!params.ticker)return (
      'Choose a named stock below. Dataset-wide price dates do not mean every stock '
      +'has the same number of usable returns.')
    if(!readiness)return 'Inspecting local sample availability…'
    return (readiness.frequency||'unknown')+' observations · '+readiness.observed_dates+
      ' recorded dates · at least '+min+' common returns required.'
  },[observedNeeded,selected?.mode,selectedDataset,readiness,min,singleSeries,params.target,params.ticker])
  const focusedFamily=selected?catalogFamily(selected):''
  const quoteAutoChoice=quoteRefs[0]?.value
  const missingHistory=!!singleSeries&&!!recommendedStock?.extendable&&
    (recommendedStock.missing_to_target??0)>0
  const pendingData=!!extensionJob&&['queued','running'].includes(extensionJob.status)
  const canCompute=!!selected&&(!observedNeeded||(!insufficient&&!!dataPlan?.runnable))
  // Prefer the agreed +20% research buffer on a single user-triggered run.
  // Merely browsing a model never sends any market-data request.
  const canCompleteAndRun=selected?.mode==='historical'&&!!selectedDataset&&
    !!dataPlan?.can_download&&(dataPlan.missing_to_target??0)>0
  const primaryLabel=resultReady?'View results & charts':
    pendingData?'Preparing original data…':
    canCompleteAndRun||missingHistory?'Get missing history (+20%) & run':
    canCompute?'Run model':
    selected?.mode==='market'&&selectedDataset==='dhan_shared'&&recordedChains.length>0&&
      !quoteRefs.length?'Use saved option quote':
    selected?.mode==='market'&&!quoteRefs.length?'Choose option data':
    'Review data inputs'
  const handlePrimary=()=>{
    if(resultReady){if(result?.run_id&&onOpenResults)onOpenResults(result.run_id);
      else setView('numbers');return}
    if(canCompleteAndRun){void extendHistory(undefined,true);return}
    // The user sees the exact recommended instrument before approving any
    // provider access; no stock is silently substituted during a model fit.
    if(missingHistory&&recommendedStock){void extendHistory(recommendedStock.ticker,true);return}
    if(canCompute){void run();return}
    if(selected?.mode==='market'&&selectedDataset==='dhan_shared'&&recordedChains.length&&
        !quoteRefs.length){void reuseRecordedChain();return}
    setInputsOpen(true)
    performModelStep(nextAction)
  }
  // Choose the first existing saved quote as a form default. No broker request,
  // source modification, or order is involved. The exact contract remains editable.
  useEffect(()=>{
    if(catalogScreen!=='detail'||selected?.mode!=='market'||!quoteAutoChoice)return
    if(quoteRefs.some(ref=>ref.value===params.quote))return
    setParams(prev=>({...prev,quote:quoteAutoChoice}))
  },[catalogScreen,selected?.id,selected?.mode,quoteAutoChoice,params.quote])
  useEffect(()=>{
    if(!aboutOpen)return
    const closeOnEscape=(event:KeyboardEvent)=>{if(event.key==='Escape')setAboutOpen(false)}
    window.addEventListener('keydown',closeOnEscape)
    return()=>window.removeEventListener('keydown',closeOnEscape)
  },[aboutOpen])

  if(catalogScreen==='custom')return <CustomModelWorkspace datasets={datasets} selectedDataset={selectedDataset} initialScriptId={customScript} onBack={()=>setCatalogScreen('catalog')}/>
  if(catalogScreen==='catalog')return <ModelCatalogLanding
    models={catalog} readiness={matrix?.models||[]} recent={savedRuns}
    sourceId={selectedDataset} sources={datasets.filter(d=>d.has_prices||d.id==='dhan_shared')} onSource={onSelectDataset}
    readinessLoading={matrixLoading} error={catalogError||matrixError} onRefresh={()=>void refreshMatrix()}
    sourceLabel={matrix?.dataset_label||datasets.find(d=>d.id===selectedDataset)?.label||''}
    onOpen={changeModel} onOpenCustom={enableCustomModels?id=>{setCustomScript(id||'');setCatalogScreen('custom')}:undefined}
    onReopen={id=>{
      const saved=savedRuns.find(run=>run.id===id)
      if(saved&&onOpenResults)onOpenResults(saved.id)
      else if(saved)void reopen(saved)
    }} onOpenResults={onOpenResults?()=>onOpenResults():undefined}/>

  return <div className={'ql-workbench ql-model-focused ql-v3-model-detail'+
    (inputsOpen?' show-input-details':'')+(presetsOpen?' show-presets':'')}>
    <header className="ql-model-focus-head">
      <div className="ql-model-focus-topline">
        <button type="button" className="ql-model-back"
          onClick={()=>{setCatalogScreen('catalog');setAboutOpen(false);window.scrollTo({top:0})}}>
          ← All models</button>
        <span>{focusedFamily}</span>
      </div>
      <div className="ql-model-focus-head-row">
        <div><span className="ql-focus-kind">{selected?.mode==='synthetic'?'Simulation':
          selected?.mode==='theoretical'?'Mathematical calculation':
          selected?.mode==='market'?'Observed option quote':'Historical market data'}</span>
          <h2>{selected?.title}</h2>
          <p>{selected?.mode==='historical'?'Fit this model to recorded market observations.':
            selected?.mode==='market'?'Calculate using an existing dated option quote.':
            'Explore the model with adjustable assumptions.'}</p>
        </div>
        <button type="button" className="ql-model-about"
          onClick={()=>setAboutOpen(true)}><BookOpen size={16}/> About & equation</button>
      </div>
      {modelPair&&<div className="ql-focus-mode" role="group" aria-label="Choose calculation input type">
        <button type="button" aria-pressed={selected?.id===modelPair.base}
          className={selected?.id===modelPair.base?'active':''}
          onClick={()=>changeModel(modelPair.base)}>Simulation</button>
        <button type="button" aria-pressed={selected?.id===modelPair.market}
          className={selected?.id===modelPair.market?'active':''}
          onClick={()=>changeModel(modelPair.market)}>
          {selected?.mode==='market'||['black_scholes','binomial','implied_vol',
            'mc_option','option_surface'].includes(modelPair.base)?
            'Use saved option quote':'Use market history'}</button>
      </div>}
    </header>
    <div className="ql-model-workflow" aria-label="Model calculation workflow"><span className={!resultReady&&!working&&!pendingData?'current':''}><b>01</b> Inputs & assumptions</span><span className={working||pendingData?'current':''}><b>02</b> Prepare & calculate</span><span className={resultReady?'current':''}><b>03</b> Results & evidence</span></div>
    <div className="ql-focus-actionbar">
      <div className="ql-focus-status">
        {resultReady?<CheckCircle2 size={17}/>:
          selected?.mode==='historical'||selected?.mode==='market'?<Database size={17}/>:
          <FlaskConical size={17}/>}
        <span>{resultReady?'Calculation saved':
          canCompute?'Ready to calculate':
          pendingData?'Preparing source data':
          selected?.mode==='historical'&&missingHistory?
            (recommendedStock?.display_name||recommendedStock?.ticker||'Selected stock')+
            ' · '+(recommendedStock?.missing_to_target??0)+' returns to preferred target':
          selected?.mode==='market'&&recordedChains.length>0&&!quoteRefs.length?
            recordedChains.length+' saved BANKNIFTY recordings available':
          observedNeeded?'Choose or complete observed inputs':'Ready to calculate'}</span>
      </div>
      <div className="ql-focus-actions">
        {observedNeeded&&<button type="button" onClick={()=>setInputsOpen(open=>!open)}
          aria-expanded={inputsOpen} className={inputsOpen?'is-active':''}>
          <Database size={15}/>{inputsOpen?'Hide data details':'Data options'}</button>}
        <button type="button" onClick={()=>setPresetsOpen(open=>!open)}
          aria-expanded={presetsOpen}><Save size={15}/> Saved setups</button>
        <button type="button" className="ql-focus-primary" onClick={handlePrimary}
          disabled={!selected||working||planLoading||pendingData}>
          {working?<LoaderCircle size={16} className="ql-spinning"/>:
            resultReady?<BarChart3 size={16}/>:
            canCompute?<Play size={16}/>:
            <ArrowRight size={16}/>}
          {working?'Calculating…':primaryLabel}</button>
      </div>
    </div>
    {aboutOpen&&selected&&<div className="ql-about-backdrop"
      onMouseDown={event=>{if(event.target===event.currentTarget)setAboutOpen(false)}}>
      <section className="ql-about-dialog" role="dialog" aria-modal="true"
        aria-label={'About '+selected.title}>
        <header><div><small>MODEL REFERENCE</small><h2>{selected.title}</h2></div>
          <button type="button" autoFocus onClick={()=>setAboutOpen(false)}
            aria-label="Close model explanation">×</button></header>
        <h3>Mathematical equation</h3>
        <div className="ql-about-equation">{selected.formula}</div>
        <h3>What this calculation does</h3><p>{selected.description}</p>
        <h3>What its inputs mean</h3>
        <dl>{selected.parameters.map(param=><div key={param.key}>
          <dt>{param.key.replaceAll('_',' ')}</dt>
          <dd>{param.description||'Adjustable model parameter.'}</dd>
        </div>)}</dl>
        <p className="ql-about-source-note">{selected.mode==='synthetic'?
          'Simulation creates reproducible hypothetical paths, not observed trades.':
          selected.mode==='theoretical'?
          'Outputs are mathematical estimates based on selected assumptions.':
          selected.mode==='market'?
          'Vendor bid/ask inputs are observations; valuation and expiry-time assumptions remain model outputs.':
          'A fitted model uses actual dated returns, subject to the documented source limitations.'}</p>
      </section>
    </div>}
    <header className="ql-intro">
      <div><span className="ql-kicker">QUANTLAB / MODEL LABORATORY</span>
        <h2>Research the model. Inspect the evidence.</h2>
        <p>Choose a mathematical family, run its Python implementation, then explore verified outputs in 2D or 3D. No placeholder performance data.</p>
      </div>
      <button type="button" className="ql-guide-button" onClick={onOpenGuide}>
        <BookOpen size={16}/> How to use QuantLab <ArrowRight size={14}/>
      </button>
    </header>

    <section className="ql-guided-next" aria-label="Research workflow">
      <div className="ql-guided-track">
        {['Choose model','Select real inputs','Run calculation','Interpret & export'].map((name,i)=>
          <span key={name} className={workflowStage===i+1?'active':workflowStage>i+1?'done':''}>
            <b>{i+1}</b>{name}</span>)}
      </div>
      <p><ArrowRight size={15}/>{workflowInstruction}</p>
    </section>
    <nav className="ql-family-tabs" aria-label="Mathematical model families">
      {SECTIONS.map((name,i)=><button type="button" key={name} onClick={()=>changeGroup(name)}
        className={'ql-family-button '+(name===group?'active':'')} aria-current={name===group?'page':undefined}>
        <span className="ql-family-index">{String(i+1).padStart(2,'0')}</span>{name}
        <small>{catalog.filter(m=>m.group===name).length}</small>
      </button>)}
    </nav>
    <div className="ql-implementation-summary" role="status">
      <CheckCircle2 size={17}/>
      <strong>{matrix?.implemented_models??catalog.filter(m=>m.status==='runnable').length}
        /{matrix?.total_models??catalog.length} registered mathematical implementations</strong>
      <span>Implemented ≠ source-ready ≠ independently verified market performance.
        Simulation and theory are working calculation modes, not unfinished demos.</span>
    </div>
    <details className="ql-model-matrix" aria-label="All model input readiness">
      <summary><div><span className="ql-kicker">MODEL COMPLETENESS / LIVE SOURCE CHECKLIST</span>
        <h3>What can run with the selected data?</h3>
        <p>Mathematical models always compute. Historical fits and option-quote calculations
          depend on genuine local source inputs. Click to inspect every model and its next action.</p></div>
        {matrix&&<span className="ql-model-matrix-count">
          {matrix.implemented_models} implemented · {matrix.historical_source_ready} historical source-ready ·
          {matrix.option_source_ready} quote-ready · {matrix.input_blocked} need inputs
        </span>}</summary>
      {matrixLoading&&<p className="ql-note" role="status">Checking local dataset and saved quote evidence…</p>}
      {matrixError&&<p className="ql-alert bad" role="alert">{matrixError}</p>}
      {matrix&&<><div className="ql-matrix-summary">
        <div><strong>{matrix.implemented_models}</strong><small>Algorithms implemented</small></div>
        <div><strong>{matrix.math_ready}</strong><small>Theoretical / simulation inputs ready</small></div>
        <div><strong>{matrix.historical_source_ready}</strong><small>Historical data source-ready</small></div>
        <div><strong>{matrix.option_source_ready}</strong><small>Original quote source-ready</small></div>
        <div><strong>{matrix.input_blocked}</strong><small>Missing model-specific inputs</small></div>
      </div>
      {matrix.data_problem&&<p className="ql-alert bad">{matrix.data_problem}</p>}
      <div className="ql-matrix-models">
        {matrix.models.map(entry=><button type="button" key={entry.id}
          onClick={()=>{setGroup(entry.group);changeModel(entry.id)}}>
          <strong>{entry.title}</strong><span className="ql-impl-badge">
            {entry.implementation_ready?'Implemented':'Implementation required'}</span>
          <span className={'ql-matrix-status '+entry.status}>
            {entry.status==='math_ready'?'Math runnable':
             entry.status==='source_available'?'Source available':
             entry.status==='need_option_quote'?'Needs option quote':
             entry.status==='fixture_only'?'Synthetic test fixture':'Needs historical data'}</span>
          <small>{entry.detail}</small>
          <em>Next: {entry.setup_steps.find(s=>s.state==='action_required')?.detail||
            entry.next_action}</em>
        </button>)}
      </div></>}
    </details>
    {catalogError&&<div className="ql-alert bad" role="alert">Model catalog unavailable: {catalogError}</div>}
    {!catalogError&&!catalog.length&&<p className="ql-muted">Connecting to the local Python model registry…</p>}
    <div className="ql-content-grid">
      <section className="ql-card ql-model-selector">
        <div className="ql-panel-title"><Layers size={17}/><h3>{group}</h3><span>{groupModels.length} visible</span></div>
        <label className="ql-field"><span>Find a model</span>
          <input type="search" value={modelSearch} placeholder="Search name or algorithm..."
            onChange={e=>setModelSearch(e.target.value)} /></label>
        <div className="ql-model-filters" role="group" aria-label="Show model types">
          {([['all','All'],['data','Uses market data'],['math','Math & simulation']] as const).map(([key,label])=>
            <button type="button" key={key} aria-pressed={modelFilter===key}
              onClick={()=>setModelFilter(key)}>{label}</button>)}
        </div>
        <div className="ql-model-list">{groupModels.map(spec=><button
          type="button" key={spec.id} className={'ql-model-option '+(modelId===spec.id?'selected':'')}
          onClick={()=>changeModel(spec.id)}>
          <span className="ql-model-title">{spec.title}</span>
          <span className="ql-impl-badge">{spec.implementation_status==='implemented'?
            'Implemented':'Needs implementation'}</span>
          <span className={'ql-mode '+spec.mode}>{MODE_LABELS[spec.mode]}</span>
          {matrix&&['historical','market'].includes(spec.mode)&&<span
            className={'ql-model-check '+(matrix.models.find(item=>item.id===spec.id)?.source_ready?'ready':'missing')}>
            {matrix.models.find(item=>item.id===spec.id)?.source_ready?
              'Source available':'Needs inputs'}</span>}
          <small>{spec.description}</small>
          {modelId===spec.id&&<CheckCircle2 size={17} className="ql-check"/>}
        </button>)}</div>
        {!groupModels.length&&<p className="ql-note">No models match that filter. Choose All or clear search.</p>}
        {savedRuns.length>0&&<div className="ql-saved-runs">
          <div className="ql-panel-title"><Database size={15}/><h3>Saved model runs</h3><span>{savedRuns.length}</span></div>
          {savedRuns.slice(0,8).map(run=><button type="button" key={run.id}
            onClick={()=>void reopen(run)} disabled={working}>
            <strong>{run.title}</strong><small>{run.mode.toUpperCase()} · {run.generated_utc?.slice(0,16).replace('T',' ')}</small>
          </button>)}
          <p className="ql-muted">Saved locally with exact parameters and source checksums. Reopen to compare or export.</p>
        </div>}
        <div className="ql-sidebar-help"><ShieldCheck size={17}/><p>Every model has validated input bounds and a documented evidence type. Live broker execution is disabled.</p></div>
      </section>
      <div className="ql-main-column">
        {selected?<><section className="ql-card ql-selected-header">
          <div><div className="ql-status-pair">
              <span className="ql-impl-badge">{selected.implementation_status==='implemented'?
                'Implemented':'Needs implementation'}</span>
              <span className={'ql-mode '+selected.mode}>{MODE_LABELS[selected.mode]}</span>
            </div>
            <h3>{selected.title}</h3><p>{selected.description}</p>
            {modelPair&&
              <div className="ql-gbm-mode-choice" role="group" aria-label="Choose model research approach">
                <button type="button" aria-pressed={selected.id===modelPair.base}
                  onClick={()=>changeModel(modelPair.base)}
                  className={selected.id===modelPair.base?'active':''}>
                  Explore mathematics (assumed parameters)</button>
                <button type="button" aria-pressed={selected.id===modelPair.market}
                  onClick={()=>changeModel(modelPair.market)}
                  className={selected.id===modelPair.market?'active':''}>
                  {modelPair.label}</button>
              </div>}
            {selected.id==='gbm_fit'&&
              <div className="ql-alert good" role="note">
                <ShieldCheck size={16}/> Fitted drift and volatility use real archived returns
                when the source is observed. The first 80% calibrates the parameters;
                the final 20% is used only for diagnostics. All fan paths are computer simulations.
              </div>}
            {selected.mode==='market'&&<div className="ql-alert warning" role="note">
              <Database size={16}/> A genuine market quote supplies bid, ask, spot, strike
              and expiry. The valuation is still a mathematical MODEL using explicitly
              assumed interest rate and dividend yield. No artificial market premium.
            </div>}
            {selected.id==='heston_proxy'&&<div className="ql-alert warning" role="note">
              <CircleAlert size={16}/> Historical realized-variance proxy only:
              stock prices cannot uniquely identify the risk-neutral Heston volatility surface.
              A full options-chain calibration needs market quotes across strikes and expiries.
            </div>}
            {selected.mode==='synthetic'&&modelPair&&
              <div className="ql-live-data-shortcut">
                <div><strong>This model is a working mathematical simulation.</strong>
                  <p>For a historical fit, use original observed prices instead of
                    assumed parameters. QuantLab checks saved Dhan data and
                    offers +20% completion where available.</p></div>
                <button type="button" onClick={()=>changeModel(modelPair.market)}>
                  <Database size={15}/> Use observed market data <ArrowRight size={14}/>
                </button>
              </div>}
            {selected.mode==='synthetic'&&<div className="ql-seed-explain" role="note">
              <strong>WORKING SEEDED SIMULATION — NOT OBSERVED MARKET DATA</strong>
              <p><b>Seeded simulation</b> means the model generates artificial scenarios
                using a fixed random seed. Use the same seed to reproduce the same paths.
                These curves are for learning and testing, <b>not</b> predictions or
                evidence of strategy performance.</p>
              <button type="button" onClick={()=>setView('method')}>
                See mathematical assumptions <ArrowRight size={13}/>
              </button>
            </div>}
          </div>
          <div className="ql-equation" aria-label="Mathematical model formula">{selected.formula}</div>
        </section>
        <section className="ql-card ql-model-recipe" aria-label="How to run this model">
          <div className="ql-panel-title"><ShieldCheck size={18}/><h3>How to run this model</h3>
            <span>{MODEL_BADGE[selected.mode]}</span></div>
          <p className="ql-note">The calculation is implemented. Each item below explains
            the inputs or actions needed to run it with the evidence type shown above.
            Mathematical readiness is different from real-market validation.</p>
          <ol className="ql-recipe-steps">
            {(setupSteps.length?setupSteps:selected.setup_steps.map((detail,i)=>({
              title:'Step '+(i+1),detail,state:'action_required' as const,action_kind:
                selected.mode==='market'?'option_quotes':
                selected.mode==='historical'?'select_dataset':'run_math'}))).map((step,i)=>{
              const ready=setupStepReady(step)
              return <li key={i} className={ready?'ql-recipe-ready':'ql-recipe-needs'}>
                {ready?<CheckCircle2 size={16}/>:<CircleAlert size={16}/>}
                <div><strong>{step.title}</strong><small>{step.detail}</small></div>
                {!ready&&<button type="button" disabled={working||planLoading}
                  onClick={()=>performModelStep(step.action_kind)}>
                  {actionText(step.action_kind)} <ArrowRight size={13}/></button>}
              </li>
            })}
          </ol>
          <div className="ql-recipe-footer">
            <span>{resultReady?'Model calculation saved':
              nextAction==='review'?'Checking exact inputs…':
              'Next recommended action: '+actionText(nextAction)}</span>
            {!resultReady&&nextAction!=='review'&&<button type="button"
              disabled={working||planLoading||Boolean(extensionJob&&['queued','running'].includes(extensionJob.status))}
              className="ql-run" onClick={()=>performModelStep(nextAction)}>
              {actionText(nextAction)} <ArrowRight size={14}/></button>}
            {resultReady&&<button type="button" onClick={()=>setView('numbers')}>
              Review saved calculations <ArrowRight size={14}/></button>}
          </div>
        </section>
        <nav className="ql-inner-tabs" aria-label="Selected model views">
          {([['configure','Parameters',SlidersHorizontal],['figures','2D / 3D Graphs',Activity],
             ['numbers','Results & diagnostics',Database],['method','Theory & limitations',BookOpen]] as const).map(
            ([id,title,Icon])=><button type="button" key={id}
              aria-current={view===id?'page':undefined}
              className={view===id?'active':''} onClick={()=>setView(id)}>
              <Icon size={15}/>{title}</button>)}
        </nav>
        {view==='configure'&&<section className="ql-card" id="ql-experiment-setup">
          <div className="ql-panel-title ql-focus-parameter-title">
            <SlidersHorizontal size={18}/><h3>Model settings</h3>
            <button type="button" onClick={()=>setShowExtraParams(show=>!show)}
              aria-expanded={showExtraParams}>
              {showExtraParams?'Fewer settings':
                'More settings ('+Math.max(0,selected.parameters.length-4)+')'}
              <ArrowRight size={14}/></button>
          </div>
          {observedNeeded&&<label className="ql-field"><span>1 · Market data source (shared library preferred)</span>
            <select aria-label="Model laboratory source dataset" value={selectedDataset} onChange={e=>onSelectDataset(e.target.value)}>
              <option value="">No dataset selected</option>
              {datasets.filter(d=>d.id==='dhan_shared'||!d.id.startsWith('dhan_')||d.id===selectedDataset).map(d=><option key={d.id} value={d.id}>{d.label}{d.ready?'':' · additional model evidence needed'}</option>)}
            </select></label>}
          {observedNeeded&&!selectedDataset&&onOpenData&&
            <button type="button" className="ql-source-needed-button" onClick={onOpenData}>
              <Database size={15}/> Open Market Library and acquire original inputs <ArrowRight size={14}/>
            </button>}
          <p className="ql-note">{dataHint}</p>
          {syntheticHistory&&<p className="ql-alert warning" role="status">
            <CircleAlert size={15}/> SYNTHETIC FIXTURE · These demo prices are generated, not
            historical market observations. Model fits are for interface/testing use only.
          </p>}
          {readinessError&&<p className="ql-alert bad">{readinessError}</p>}
          {selected.mode==='historical'&&readiness&&<div className="ql-readiness">
            <div><strong>{readiness.observed_dates??0}</strong>
              <small>Dataset-wide dates (not per-stock returns)</small></div>
            <div><strong>{readiness.eligible_assets_60??0}</strong><small>Assets with 60+ returns</small></div>
            <div><strong>{readiness.eligible_assets_180??0}</strong><small>Assets with 180+ returns</small></div>
          </div>}
          {observedNeeded&&selectedDataset&&<div className="ql-coverage-panel" role="region" aria-label="Model data requirements">
            <div className="ql-panel-title"><Database size={17}/><h3>Data requirements & shared history</h3></div>
            {planLoading?<p className="ql-muted"><LoaderCircle size={14} className="ql-spinning"/> Checking aligned observations…</p>:
            dataPlan?<>{selected.mode==='historical'&&<div className="ql-coverage-stats">
              <div><small>{singleSeries?'Selected series: valid returns':'Aligned returns across selected assets'}</small>
                <strong>{dataPlan.common_returns===null||dataPlan.common_returns===undefined?
                  'Select a stock':dataPlan.common_returns}</strong></div>
              <div><small>Model minimum</small><strong>{dataPlan.min_returns}</strong></div>
              <div><small>Preferred +20% target</small><strong>{dataPlan.target_returns}</strong></div>
              <div><small>Still needed for target</small>
                <strong>{dataPlan.missing_to_target===null||dataPlan.missing_to_target===undefined?
                  'Choose stock':dataPlan.missing_to_target}</strong></div>
            </div>}
              <p className={dataPlan.runnable?'ql-alert good':'ql-alert warning'}>
                {dataPlan.runnable?<CheckCircle2 size={16}/>:<CircleAlert size={16}/>}
                {dataPlan.message}{dataPlan.status==='ready_minimum'?' The model can run, but the preferred research buffer is not yet met.':''}
              </p>
              {dataPlan.next_action&&<div className="ql-coverage-next" role="region" aria-label="Recommended next action">
                <strong>Next action: {dataPlan.next_action.label}</strong>
                <p>{dataPlan.next_action.detail}</p>
                {dataPlan.next_action.kind==='download'&&<button type="button"
                  disabled={!!extensionJob&&['queued','running'].includes(extensionJob.status)}
                  onClick={()=>void extendHistory()}><Download size={14}/> {dataPlan.next_action.label}</button>}
                {dataPlan.next_action.kind==='data_library'&&onOpenData&&<button type="button"
                  onClick={onOpenData}>Open Data Library <ArrowRight size={14}/></button>}
                {dataPlan.next_action.kind==='select_stock'&&<button type="button"
                  onClick={()=>document.querySelector<HTMLSelectElement>('[aria-label="Select a stock to run or complete"]')?.focus()}>Choose saved stock <ArrowRight size={14}/></button>}
                {dataPlan.next_action.kind==='option_quotes'&&<button type="button"
                  onClick={()=>document.querySelector('[aria-label="Import original provider option quotes"]')?.scrollIntoView({behavior:'smooth',block:'start'})}>Fetch or import quotes <ArrowRight size={14}/></button>}
                {dataPlan.next_action.kind==='run'&&<button type="button"
                  disabled={working||insufficient} onClick={()=>void run()}><Play size={14}/> Run selected model</button>}
              </div>}
              {dataPlan.can_download&&<div className="ql-download-offer" id="ql-one-click-backfill">
                <h4>Get missing data (+20% buffer) · {dataPlan.selected_ticker||'selected stocks'}</h4>
                <p>QuantLab will first reuse your existing Dhan candles, then download
                  only uncovered date windows. It will append original observed closes to
                  the shared dataset, recheck the model, and retain your chosen stock.
                  The original prepared dataset stays unchanged.</p>
                <p className="ql-note">Minimum: {dataPlan.min_returns} returns ·
                  preferred +20%: {dataPlan.target_returns} · currently:
                  {dataPlan.common_returns??'not selected'} · additional target:
                  {dataPlan.missing_to_target??'unknown'}.
                  Source availability and exchange sessions determine the final count.</p>
                <div className="ql-coverage-stats">
                  <div><small>Calendar weekdays in candidate window</small>
                    <strong>{dataPlan.estimated_calendar_weekdays??'N/A'}</strong></div>
                  <div><small>Max instrument-weekday combinations</small>
                    <strong>{dataPlan.estimated_max_instrument_day_requests??'N/A'}</strong></div>
                  <div><small>Instrument-calendar days already cached</small>
                    <strong>{dataPlan.cached_instrument_calendar_days??'N/A'}</strong></div>
                  <div><small>Uncovered date windows</small>
                    <strong>{dataPlan.missing_uncovered_windows??'N/A'}</strong></div>
                  <div><small>Estimated NEW Dhan daily requests</small>
                    <strong>{dataPlan.estimated_vendor_daily_requests??'N/A'}</strong></div>
                </div>
                <p className="ql-note">{dataPlan.request_scope_note}</p>
                <button type="button" disabled={!!extensionJob&&['queued','running'].includes(extensionJob.status)}
                  onClick={()=>void extendHistory()}>
                  <Download size={15}/> {extensionJob&&['queued','running'].includes(extensionJob.status)?
                    'Downloading & preparing…':
                    'Get missing data automatically (+20%)'}
                </button>
              </div>}
              {selected.mode==='historical'&&!dataPlan.can_download&&dataPlan.download_explanation&&
                !['ready_with_buffer','select_ticker'].includes(dataPlan.status)&&
                <div className="ql-coverage-next">
                  <p>{dataPlan.download_explanation}</p>
                  {onOpenData&&<button type="button" onClick={onOpenData}>
                    Open Data Library to fix source <ArrowRight size={14}/></button>}
                </div>}
              {singleSeries&&dataPlan.status==='select_ticker'&&
                sourceChoices?.auto_download_supported&&recommendedStock&&
                recommendedStock.extendable&&(recommendedStock.missing_to_target??0)>0&&
                <div className="ql-download-offer ql-auto-recommended">
                  <h4>Complete recommended stock in one click</h4>
                  <p><strong>{recommendedStock.display_name||recommendedStock.ticker}</strong> has
                    {recommendedStock.returns} observed returns; the +20% target is
                    {dataPlan.target_returns}. Clicking confirms this specific stock
                    and requests only missing Dhan history. No synthetic prices.</p>
                  <button type="button" disabled={!!extensionJob&&['queued','running'].includes(extensionJob.status)}
                    onClick={()=>void extendHistory(recommendedStock.ticker)}>
                    <Download size={15}/> Complete {recommendedStock.display_name||recommendedStock.ticker}
                    {' '}to {dataPlan.target_returns} returns (+20%)
                  </button>
                </div>}
            </>:<p className="ql-muted">No model coverage result yet.</p>}
            {planError&&<p className="ql-alert bad">{planError}</p>}
            {extensionJob&&['queued','running'].includes(extensionJob.status)&&
              <div className="ql-extension-progress" role="status">
                <LoaderCircle size={17} className="ql-spinning"/>
                <div><strong>{extensionJob.stage||'Completing historical market data…'}</strong>
                  <p>{Math.round(extensionJob.percent??0)}% · Reusing original Dhan cache,
                    fetching uncovered dates, then preparing shared stock history.</p>
                  <progress max={100} value={extensionJob.percent??0}/>
                  <button type="button" disabled={extensionJob.cancellable===false}
                    onClick={()=>void cancelExtension()}>Cancel at safe checkpoint</button>
                </div>
              </div>}
            {extensionMessage&&<p className={extensionJob?.result?.status==='ready'?
                'ql-alert good':'ql-alert warning'} role="status">
              <CheckCircle2 size={16}/>{extensionMessage}</p>}
            {extensionError&&<p className="ql-alert bad" role="alert">{extensionError}</p>}
          </div>}
          {singleSeries&&selectedDataset&&<div className="ql-source-picker" role="region"
            aria-label="Eligible historical stock inputs">
            <div className="ql-panel-title"><ShieldCheck size={16}/>
              <h3>2 · Choose an actual series</h3>
              <span>{sourceChoices?.eligible_count??0} eligible stock(s)</span></div>
            {sourceChoiceLoading&&<p className="ql-note">Checking source continuity and exact stock eligibility…</p>}
            {sourceChoiceError&&<p className="ql-alert bad" role="alert">{sourceChoiceError}</p>}
            {sourceChoices&&<div className="ql-source-options">
              {sourceChoices.synthetic_fixture&&<p className="ql-alert warning">
                Synthetic fixture: numerical execution is possible, but it is not observed-market evidence.</p>}
              {['gbm_fit','merton_fit'].includes(selected.id)&&<div className="ql-source-option">
                <strong>NIFTY total-return benchmark</strong>
                <span className={sourceChoices.tri.runnable?'ql-pill-ready':'ql-pill-missing'}>
                  {sourceChoices.tri.runnable?'Original TRI ready':'TRI not ready'}</span>
                <small>{sourceChoices.tri.reason}</small>
                {sourceChoices.tri.runnable&&params.target!=='benchmark_tri'&&<button type="button"
                  onClick={()=>setParams(prev=>({...prev,target:'benchmark_tri',ticker:''}))}>
                  Use original NIFTY TRI</button>}
              </div>}
              <div className="ql-source-option">
                <strong>Stock prices</strong><span className={sourceChoices.eligible_count>0?
                  'ql-pill-ready':'ql-pill-missing'}>
                  {sourceChoices.eligible_count} ready · {sourceChoices.extendable_count??0}
                  {' '}available for extension</span>
                <small>Choose a stock even if it needs more history.
                  The +20% downloader appears after selection; original prices are never fabricated.</small>
                {params.target!=='stock'&&<button type="button"
                  onClick={()=>setParams(prev=>({...prev,target:'stock',ticker:''}))}>
                  Use stock prices <ArrowRight size={13}/></button>}
                {sourceChoices.candidates.length>0&&sourceChoices.eligible_count===0&&
                  <small>Most complete available: {sourceChoices.candidates[0].display_name||
                    sourceChoices.candidates[0].ticker} · {sourceChoices.candidates[0].returns} returns.
                    It can still be selected and extended.</small>}
              </div>
            </div>}
          </div>}
          {selected.mode==='market'&&<div className="ql-quote-import" role="region"
             aria-label="Import original provider option quotes">
            <div className="ql-panel-title"><Database size={16}/>
              <h3>Original option quote snapshots · source-bound</h3>
              <span>{quoteRefs.length} saved contracts</span></div>
            <p>Fetch today's original bid/ask from Dhan, or import a source CSV.
              Saved quotes are reused across all five option models. QuantLab never
              fabricates a market premium.</p>
            <div className="ql-dhan-quote-fetch">
              <div className="ql-panel-title"><Activity size={15}/>
                <h3>Automatic current option chain · Dhan</h3></div>
              <p>Use your existing local Dhan token to fetch NIFTY 50 or BANK NIFTY best bid/ask
                and exact strikes. Fetch is read-only; underlying IDs and upcoming expiry
                are resolved automatically. Quote timestamps are local capture times;
                the regular-session 15:30 IST expiry time is an explicit assumption.</p>
              <div className="ql-dhan-quote-controls">
                <label className="ql-field"><span>Index underlying</span>
                  <select value={dhanUnderlying}
                    onChange={e=>setDhanUnderlying(e.target.value as 'NIFTY50'|'BANKNIFTY')}
                    disabled={!!dhanQuoteJob&&['queued','running'].includes(dhanQuoteJob.status)}>
                    <option value="NIFTY50">NIFTY 50 · Dhan instrument 13</option>
                    <option value="BANKNIFTY">BANK NIFTY · Dhan instrument 25</option>
                  </select></label>
                <button type="button"
                  disabled={!selectedDataset||quoteLoading||
                    !!dhanQuoteJob&&['queued','running'].includes(dhanQuoteJob.status)}
                  onClick={()=>void fetchDhanOptionChain()}>
                  <Download size={14}/>
                  {dhanQuoteJob&&['queued','running'].includes(dhanQuoteJob.status)?
                    'Fetching Dhan option chain…':'Fetch current Dhan quotes (read-only)'}
                </button>
              </div>
              {dhanQuoteMessage&&<p role="status" className="ql-alert good">{dhanQuoteMessage}</p>}
              {dhanQuoteError&&<p role="alert" className="ql-alert bad">{dhanQuoteError}</p>}
              <p className="ql-note">Dhan subscription/token must permit option-chain API access.
                A live snapshot is not historical options backtest data. No credential
                or proprietary quote is sent to this browser.</p>
            </div>
            {selectedDataset==='dhan_shared'&&<div className="ql-dhan-quote-fetch"
              role="region" aria-label="Reuse recorded BANKNIFTY option chain">
              <div className="ql-panel-title"><Database size={15}/>
                <h3>Reuse existing BANKNIFTY recording · no new Dhan request</h3></div>
              <p>QuantLab also stores BANKNIFTY option chains when your read-only recorder is
                armed. Reuse a SHA-checked saved observation directly for all five quote
                models, without fetching it again. This creates a dataset-bound model
                input, not a new market dataset or trading order.</p>
              <div className="ql-dhan-quote-controls">
                <label className="ql-field"><span>Recorded original-source snapshot</span>
                  <select aria-label="Select saved BANKNIFTY chain"
                    value={recordedChainSha}
                    onChange={e=>setRecordedChainSha(e.target.value)}
                    disabled={recordedLoading}>
                    {!recordedChains.length&&<option value="">No eligible saved chain</option>}
                    {recordedChains.map(chain=><option key={chain.snapshot_sha256}
                      value={chain.snapshot_sha256}>
                      {chain.captured_at.slice(0,16).replace('T',' ')} UTC ·
                      {chain.expiry} expiry · {chain.valid_contracts} valid quotes ·
                      {chain.received_during_scheduled_nse_hours?
                        'received during scheduled NSE hours':'off-hours receive time'}
                    </option>)}
                  </select></label>
                <button type="button" onClick={()=>void reuseRecordedChain()}
                  disabled={!recordedChainSha||recordedLoading}>
                  <Database size={14}/>
                  {recordedLoading?'Validating saved chain…':'Use this saved observation'}
                </button>
                <button type="button" disabled={recordedLoading}
                  onClick={()=>void refreshRecordedChains()}>
                  <Activity size={14}/> Recheck saved chains
                </button>
              </div>
              <p className="ql-note">QuantLab preselects the newest snapshot whose
                local receive clock falls within scheduled weekday NSE hours
                (09:15–15:30 IST). This is a clock check, NOT a verified trading-session
                or exchange quote timestamp. Historical observations are not executable live
                prices. Dhan's original vendor JSON was not retained by this recorder;
                quote receive time is local, and expiry time assumes 15:30 IST.
                A saved observation is never reconstructed from BANKNIFTY spot candles.</p>
              {recordedMessage&&<p className="ql-alert good" role="status">{recordedMessage}</p>}
              {recordedError&&<p className="ql-alert bad" role="alert">{recordedError}</p>}
            </div>}
            <details className="ql-advanced-import">
              <summary>Alternative · Import original provider quote CSV</summary>
              <p>CSV columns: <code>captured_at,provider,underlying,underlying_spot,
                expiry_at,strike,option_type,bid,ask</code>. Both timestamps require
                UTC offsets. This is a fallback when the Dhan chain API is unavailable.</p>
            <div className="ql-actions">
              <button type="button" onClick={()=>{
                const text='captured_at,provider,underlying,underlying_spot,expiry_at,strike,option_type,bid,ask\n'
                const url=URL.createObjectURL(new Blob([text],{type:'text/csv'}))
                const anchor=document.createElement('a');anchor.href=url
                anchor.download='quantlab_option_quotes_blank_template.csv'
                anchor.click();URL.revokeObjectURL(url)
              }}><Download size={14}/> Download blank CSV template</button>
            </div>
            <label className="ql-field"><span>Choose original option quote CSV</span>
              <input type="file" accept=".csv,text/csv"
                disabled={!selectedDataset||quoteLoading}
                onChange={e=>setQuoteFile(e.target.files?.[0]||null)}/></label>
            <label className="ql-quote-ack"><input type="checkbox"
              checked={quoteConfirmed} onChange={e=>setQuoteConfirmed(e.target.checked)}/>
              I confirm this is a source-provided quote export; these are not generated prices.</label>
            <div className="ql-actions"><button type="button"
              disabled={!selectedDataset||!quoteFile||!quoteConfirmed||quoteLoading}
              onClick={()=>void uploadOptionQuotes()}>
              <Database size={14}/>{quoteLoading?'Importing original quote…':'Import & version quote snapshot'}</button>
              <button type="button" disabled={!selectedDataset||quoteLoading}
                onClick={()=>void refreshQuotes()}><Activity size={14}/> Refresh saved quotes</button></div>
            {quoteError&&<div className="ql-alert bad" role="alert">{quoteError}</div>}
            {quoteMessage&&<div className="ql-alert good" role="status">{quoteMessage}</div>}
            </details>
          </div>}
          {singleSeries&&<p className="ql-note">
            Select an actual named source series, then run the historical model. OU and
            Heston volatility proxies require daily stock candles; GBM and Merton can
            also use the appropriate original TRI when sufficient. Splits/bonuses
            adjustments do not establish dividend-reinvested stock returns.</p>}
          {selected.mode==='market'&&quoteRefs.length>10&&
            <label className="ql-field"><span>Filter saved option contracts</span>
              <input type="search" placeholder="Underlying, strike, expiry or provider"
                value={quoteSearch} onChange={e=>setQuoteSearch(e.target.value)}/>
              <small>Showing up to 150 matches from {quoteRefs.length} source contracts.
                The selected contract always stays available.</small></label>}
          {singleSeries&&params.target==='stock'&&
            (sourceChoices?.candidate_count??0)>12&&
            <label className="ql-field ql-stock-search"><span>Search saved Dhan stocks</span>
              <input type="search" placeholder="Ticker or company..."
                value={stockSearch} onChange={e=>setStockSearch(e.target.value)}/>
              <small>{matchedStocks.length} matching stock(s), including incomplete histories.
                Choose one to activate +20% automatic completion.</small>
            </label>}
          <div className="ql-param-grid">{selected.parameters
            .filter((spec,index)=>showExtraParams||index<4||
              ['quote','symbol'].includes(spec.type)||spec.key==='target')
            .map(spec=><label className="ql-field" key={spec.key} title={spec.description||undefined}>
            <span>{spec.key.replaceAll('_',' ')}</span>
            {spec.type==='select'?<select value={String(params[spec.key]??spec.default)}
              onChange={e=>setParams({...params,[spec.key]:e.target.value})}>
              {spec.options?.map(opt=><option key={opt} value={opt}>{opt}</option>)}
            </select>:spec.type==='quote'?<select
              aria-label="Select an original option quote contract"
              value={String(params[spec.key]??spec.default)}
              onChange={e=>setParams({...params,[spec.key]:e.target.value})}>
              <option value="">Select saved original option quote / contract</option>
              {shownQuoteRefs.map(item=><option key={item.value} value={item.value}>{item.label}</option>)}
            </select>:spec.type==='symbol'&&singleSeries&&params.target==='stock'&&
              (sourceChoices?.candidate_count??0)>0?<select
                aria-label="Select a stock to run or complete"
                value={String(params[spec.key]??spec.default)}
                onChange={e=>setParams({...params,[spec.key]:e.target.value})}>
                <option value="">Choose a stock (ready or needs more history)</option>
                {matchedStocks.map(candidate=>
                  <option value={candidate.ticker} key={candidate.ticker}>
                    {candidate.display_name||candidate.ticker} · {candidate.returns} returns ·
                    {candidate.runnable?'Ready':
                      candidate.extendable?'Needs '+(candidate.missing_to_target??'?')+' for +20%':
                        'Source gap · review data'}</option>)}
                {!!params[spec.key]&&!matchedStocks.some(c=>
                  c.ticker===params[spec.key])&&
                  <option value={String(params[spec.key])}>
                    Previously selected · {String(params[spec.key])} (recheck)</option>}
              </select>:spec.type==='symbol'?<input type="text"
              autoComplete="off" value={String(params[spec.key]??spec.default)}
              placeholder="Choose ticker from dataset" maxLength={32}
              disabled={singleSeries&&params.target!=='stock'}
              onChange={e=>setParams({...params,[spec.key]:e.target.value})}/>:
            <input type="number" aria-label={'Model parameter: '+spec.key}
              value={params[spec.key]??spec.default}
              min={spec.min} max={spec.max} step={spec.step}
              onChange={e=>setParams({...params,[spec.key]:e.target.value===''?NaN:Number(e.target.value)})}/>}
            {spec.description&&<small>{spec.description}</small>}
          </label>)}</div>
          <div className="ql-config-library">
            <div className="ql-panel-title"><Save size={17}/><h3>Reusable model configurations</h3>
              <span>{configs.filter(x=>x.payload.model_id===selected.id).length} saved</span></div>
            <p className="ql-note">Presets store the exact parameters and selected dataset reference. Draft edits are also saved locally as you type.</p>
            <div className="ql-actions">
              <button type="button" disabled={configBusy} onClick={()=>void storeConfig()}>
                <Save size={15}/> Save current configuration</button>
              {onOpenWorkspace&&<button type="button" onClick={onOpenWorkspace}>
                <ArrowRight size={14}/> Open Research Workspace</button>}
            </div>
            {configs.filter(item=>item.payload.model_id===selected.id).map(item=>
              <div className="ql-config-row" key={item.id}>
                <div><strong>{item.title}</strong><small>{item.payload.dataset_id||'No historical dataset'}</small></div>
                <button type="button" title="Load configuration" disabled={configBusy}
                  onClick={()=>applyConfig(item)}><ArrowRight size={14}/> Load</button>
                <button type="button" aria-label={'Duplicate '+item.title} disabled={configBusy}
                  onClick={()=>void storeConfig(item)}><Copy size={14}/></button>
                <button type="button" aria-label={'Favorite '+item.title} disabled={configBusy}
                  onClick={()=>void configAction(item,item.favorite?'unfavorite':'favorite')}>
                  <Heart size={14} fill={item.favorite?'currentColor':'none'}/></button>
                <button type="button" aria-label={'Delete '+item.title} disabled={configBusy}
                  onClick={()=>void configAction(item,'trash')}><Trash2 size={14}/></button>
              </div>)}
            {configMessage&&<p className="ql-note" role="status">{configMessage}</p>}
          </div>
          {insufficient&&<p className="ql-alert warning"><CircleAlert size={16}/> {dataHint}
            {readiness?.has_prices!==false?' Use a longer history or a theoretical model.':''}</p>}
          {error&&<p className="ql-alert bad" role="alert"><CircleAlert size={16}/>{error}</p>}
          <div className="ql-actions"><button type="button" className="ql-run" disabled={working||!!insufficient}
            onClick={()=>void run()}>
            {working?<LoaderCircle size={16} className="ql-spinning"/>:<Play size={16}/>}
            {working?'Computing in Python…':'Run selected model'}
          </button>
          <span>Read-only · No trading orders · Deterministic seeds where applicable</span></div>
        </section>}
        {view==='figures'&&result&&result.model_id===selected.id&&
          <ModelResultBrief result={result}
            onOpenFigures={()=>setView('figures')}
            onOpenMetrics={()=>setView('numbers')}
            onOpenMethod={()=>setView('method')}/>}
        {view==='figures'&&<section className="ql-figures">
          {result&&['gbm_fit','ou_fit','merton_fit','heston_proxy'].includes(result.model_id)&&
            <div className="ql-alert warning" role="note">
              <CircleAlert size={16}/> <strong>HISTORICAL PARAMETERS · SEEDED SIMULATION</strong>
              <span> Observed returns/volatility come from the selected dataset; forward fans are seeded simulations.
                Heston is a historical volatility PROXY, not a uniquely identified options calibration.
                Consult the model-specific holdout and baseline measurements.</span>
            </div>}
          {result&&result.model_id===selected.id&&result.mode==='market'&&
            <div className="ql-alert warning" role="note">
              <CircleAlert size={16}/> <strong>OBSERVED QUOTE INPUTS · THEORETICAL MODEL OUTPUTS</strong>
              <span> Vendor bid/ask are real source inputs. Model premium, implied volatility,
                simulated payoffs or 3D surface are analytical/numerical outputs,
                not a historical options backtest or guaranteed executable trade.</span>
            </div>}
          {result&&result.model_id===selected.id&&result.mode==='synthetic'&&
            <div className="ql-alert warning" role="note">
              <CircleAlert size={16}/> <strong>COMPUTED SEEDED SIMULATION · HYPOTHETICAL RESULTS</strong>
              <span> The graph shows reproducible computer-generated paths, not observed stock
                prices, forecasts, or verified backtest returns.</span>
            </div>}
          {result&&result.model_id===selected.id?
            result.plots.length?result.plots.map((plot,i)=><ResearchPlot key={i} plot={plot}
              provenance={result.mode}/>):
            <div className="ql-card ql-empty">The selected computation returned no figures. Inspect its numerical results.</div>
            :<div className="ql-card ql-empty"><Activity size={24}/>
              <h3>Run {selected.title} to generate graphs</h3><p>Every graph comes from the Python model, not a static illustration.</p>
              <button type="button" onClick={()=>setView('configure')}>Configure model <ArrowRight size={15}/></button>
            </div>}
        </section>}
        {view==='numbers'&&<section className="ql-card">
          <div className="ql-panel-title"><Database size={17}/><h3>Computed measurements</h3></div>
          {result&&result.model_id===selected.id?<><div className="ql-metrics">
            {result.metrics.map((m,i)=><div key={i}><small>{m.label}</small>
              <strong>{formatMetric(m.label,m.value,m.unit).value}</strong><span>{formatMetric(m.label,m.value,m.unit).unit}</span></div>)}</div>
            {result.source&&<div className="ql-source"><h4>Actual dataset lineage</h4>
              <p>{result.source.dataset_label} · {result.source.source_file} · {result.source.frequency} · {result.source.observations} common observed returns</p>
              <p>{result.source.from_date} → {result.source.to_date} · {result.source.assets.join(', ')}</p>
              <small>Selection rule: {result.source.selection_rule}</small></div>}
            {!!result.table.length&&<div className="ql-table-scroll">
              <table><thead><tr>{Object.keys(result.table[0]).map(k=><th key={k}>{k.replaceAll('_',' ')}</th>)}</tr></thead>
                <tbody>{result.table.slice(0,30).map((row,i)=><tr key={i}>{Object.keys(result.table[0]).map(k=>
                  <td key={k}>{valueText(row[k])}</td>)}</tr>)}</tbody></table>
            </div>}
            <div className="ql-actions"><button type="button" onClick={()=>exportResult(selected.id,result,'json')}><Download size={15}/> Export reproducible JSON</button>
              <button type="button" onClick={()=>exportResult(selected.id,result,'csv')}><Download size={15}/> Export table CSV</button></div>
            {result.run_id&&<div className="ql-config-library">
              <div className="ql-panel-title"><BookOpen size={16}/><h3>Add computed result to a research report</h3></div>
              <div className="ql-actions">
                <label className="ql-field"><span>Research notebook</span>
                  <select value={notebookTarget} onChange={e=>setNotebookTarget(e.target.value)}>
                    <option value="">Choose notebook</option>
                    {notebooks.map(n=><option value={n.id} key={n.id}>{n.title}</option>)}
                  </select></label>
                <button disabled={configBusy||!notebookTarget} onClick={()=>void addRunToNotebook()}>
                  <Save size={14}/> Add model result to report</button>
              </div>
              {configMessage&&<p className="ql-note" role="status">{configMessage}</p>}
            </div>}
          </>:<div className="ql-empty">Run this model to inspect exact metrics, selected assets and numerical diagnostics.</div>}
        </section>}
        {view==='method'&&<section className="ql-card">
          <div className="ql-panel-title"><BookOpen size={17}/><h3>Mathematics and research interpretation</h3></div>
          <div className="ql-method"><h4>Mathematical definition</h4><p className="ql-formula">{selected.formula}</p>
            <h4>What this model computes</h4><p>{selected.description}</p>
            <h4>Evidence requirement</h4><p>{selected.mode==='market'?
              'Use original source-dated option bid/ask snapshots for one named contract. Rate and dividend yield are assumptions; the same-quote implied volatility fit is not independent market validation.'
              :selected.mode==='historical'?
              'Fits to observed local prices. At least '+selected.min_observations+' common finite return observations are required; incomplete sessions are not filled. Reported fit is in-sample unless a strict validation algorithm is explicitly selected.'
              :selected.mode==='synthetic'?
              'This is a seeded synthetic simulation; select a seed to reproduce paths. It is not an empirical forecast or trading signal.'
              :'This is an analytical or numerical theoretical experiment. Inputs are user assumptions, not measured market quotes.'}</p>
            <h4>Limits and responsible reporting</h4>
            <p>Prepared Dhan index spot benchmarks are price-index series, not dividend-reinvested total returns. Splits, delistings, data-vintage issues and actual execution costs need independent review before performance claims.</p>
            {result?.limitations.map((message,i)=><div className="ql-alert warning" key={i}>{message}</div>)}
            <h4>Steps to execute this model</h4>
            <ol>{selected.setup_steps.map((step,i)=><li key={i}>{step}</li>)}</ol>
            <button type="button" className="ql-guide-button" onClick={onOpenGuide}><BookOpen size={14}/> Open complete user guide</button>
          </div>
        </section>}
        {result&&<div className="ql-status-banner"><CheckCircle2 size={16}/>
          <strong>{result.title} calculated</strong>
          <span>{result.mode.toUpperCase()} · {indiaStamp(result.generated_utc)}</span>
          <button type="button" onClick={()=>setView('numbers')}>Review results <ArrowRight size={13}/></button>
          {onOpenWorkspace&&<button type="button" onClick={onOpenWorkspace}>
            Compare in Research Workspace <ArrowRight size={13}/></button>}
        </div>}
        </>:<section className="ql-card ql-empty">Select a registered model to begin.</section>}
      </div>
    </div>
  </div>
}
