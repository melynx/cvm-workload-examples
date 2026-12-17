const $ = id => document.getElementById(id);
const icon = name => '<svg aria-hidden="true"><use href="#' + name + '"/></svg>';
const fmt = n => Number(n).toLocaleString("en-US");
const short = s => s.slice(0, 7) + '…' + s.slice(-5);
const bytes = n => (n/1048576).toFixed(2) + " MiB";
const seconds = n => n < .001 ? '<1 ms' : n < 1 ? Math.round(n*1000)+' ms' : n.toFixed(2)+' s';
function clock(n) {
  return String(Math.floor(n/60)).padStart(2,'0')+':'+(Math.floor(n*10)%600/10).toFixed(1).padStart(4,'0');
}
const standard = [
  ["attest","Attest VM and GPU","Check the VM, workload and NVIDIA evidence",
    "Atakit verifies fresh hardware evidence against the signed trust packs on the dashboard host. The VM uses Google Cloud AMD SEV. The GPU has a separate signed report. A passing report identifies the environment. It cannot establish which device performed each instruction."],
  ["tls","Secure the connection","Check both identities over TLS 1.3",
    "The VM session key signs the gateway certificate fingerprint. The client checks the signature, connects to that exact certificate and presents its own enrolled certificate. Only then does it submit the request and a fresh random value called a nonce."],
  ["prove","Generate SP1 proof","Send the block to the confidential GPU worker",
    "The worker selects a pinned Ethereum execution input for this block and requests a compressed proof from the SP1 CUDA server. The timer covers the wait for the response. The service does not send progress estimates."],
  ["receipt","Check signed receipt","Match the session, nonce and proof digest",
    "The local client hashes the returned bytes with SHA-256 and checks the Portal signature over that hash, the block number, the fresh nonce and this session identifier. A receipt alone cannot establish execution correctness."],
  ["verify","Verify proof locally","Derive the program key and verify the proof",
    "The Rust verifier runs on the dashboard host. It derives the SP1 verification key from a pinned RSP Ethereum execution program, requires a compressed proof, checks the proof and checks the committed Ethereum header."],
  ["header","Match Ethereum header","Recompute the mainnet block hash",
    "The client rebuilds the public header from the pinned Ethereum JSON fields, checks its binary representation and recomputes the block hash using Ethereum RLP encoding and Keccak-256. This checks a historical execution against a fixed reference. It does not verify chain consensus or finality."]
];
let live, run, blocks=[], selected, elapsed=0, at=0, submitBusy=false, archived=false, replay=0;
let offline=false, timer, popup, generation=0;
const latestStages = [
  ["pin","Pin the latest block","Read the current Ethereum mainnet head",
   "The client asks the configured Ethereum node for its latest block. It checks chain ID 1 and recomputes the block hash from the header. This request keeps that exact block as Ethereum advances."],
  ["fetch","Build execution input","Read accounts, storage and state proofs",
   "RSP runs the block locally and requests the state it touches, including proofs for accounts and storage slots. This can take several minutes. RSP checks the resulting state root before assembling the input, also called a witness."],
  ["execute","Replay in SP1","Check the result with upstream RSP",
   "The local SP1 virtual machine runs the upstream Ethereum program. RSP checks its output against the block hash. The client also checks the gas used and transaction count before sending the witness."],
  standard[0],standard[1],
  ["prove","Generate SP1 proof","Run RSP on the confidential GPU worker",
   "The worker sends the prepared witness and its built-in RSP program to the SP1 CUDA server. This duration covers the response time. The server does not report a percentage."],
  ["receipt","Check signed receipt","Verify the session, witness and proof digests",
   standard[3][3]+" For a live request, the signature also covers the Ethereum block hash and the SHA-256 digest of the exact witness."],
  standard[4],
  ["header","Recheck the block","Compare the proven hash with mainnet again",
   "The verifier computes the hash of the header committed by the proof. The client asks its Ethereum node for the original height again and rejects a changed hash. This checks execution. The node supplies the chain view. The client does not verify consensus or finality."]
];
let stages,steps;
function setStages(latest){
  const next=latest?latestStages:standard;
  if(next===stages)return;
  stages=next;
  $('steps').replaceChildren();
  $('steps').classList.toggle('extended',latest);
  steps=stages.map(([key,title,subtitle],i)=>{
  const button=document.createElement('button');
  button.className='step wait';
  button.innerHTML='<span class="node">'+(i+1)+'</span><span class="caption"><strong>'+title+'</strong><small>'+subtitle+'</small></span><time></time>'+icon('next');
  button.onclick=()=>openStep(i); $('steps').append(button);return button;
  });
}
function toast(text){
  clearTimeout(popup);$('toast').textContent=text;$('toast').hidden=false;
  popup=setTimeout(()=>$('toast').hidden=true,2100)
}
function event(i){return run?.events.find(e=>e.name===stages[i][0])}
function byName(name){return run?.events.find(e=>e.name===name)}
function displayBlock(){
  const b=selected==='latest'?byName('pin')?.data:blocks.find(b=>Number(b.number)===selected);
  $('mode').textContent=selected==='latest'?(b?'Pinned at request':'Live mainnet'):'Historical fixture';
  $('mode').classList.toggle('live',selected==='latest');
  $('copyhash').hidden=!b;
  $('numbers').hidden=!b;
  $('hint').hidden=!!b;
  $('block').value=selected;
  $('height').textContent=b?'Block '+fmt(b.number):'Latest block';
  if(!b)return;
  $('hash').textContent=short(b.hash);
  $('copyhash').onclick=async()=>{
    try{await navigator.clipboard.writeText(b.hash);toast('Block hash copied')}
    catch{drawer("Block hash");field("Keccak-256",b.hash)}
  };
  $('tx').textContent=fmt(b.transactionCount)+' transactions';
  $('gas').textContent=fmt(b.gasUsed)+' gas';
  $('date').textContent=new Date(Number(b.timestamp)*1000).toLocaleDateString('en-GB',{timeZone:'UTC',day:'numeric',month:'short',year:'numeric'})
}
function describe(i,data) {
  switch(stages[i][0]){
    case 'pin':return 'Mainnet · Block '+fmt(data.number)+' · '+fmt(data.transactionCount)+' tx';
    case 'fetch':return fmt(data.accounts)+' accounts · '+fmt(data.slots)+' storage reads';
    case 'execute':return fmt(data.cycles)+' cycles · '+bytes(data.bytes);
    case 'attest':return data.checks.length+' checks passed · '+data.checks.filter(x=>x.name.startsWith('gpu-')).length+' GPU checks';
    case 'tls':return 'Mutual TLS 1.3 · Certificate pinned';
    case 'prove':return bytes(data.bytes)+' received · Block '+fmt(data.block);
    case 'receipt':return 'Signature, nonce and SHA-256 matched';
    case 'verify':return 'SP1 compressed proof accepted';
    case 'header':return (data.length?data.length+' bytes matched':'Hash still matches')+' · '+short(data.hash)
  }
}
function tick(){
  if(!run)return;
  const active=run.status==='running';
  const total=elapsed+((active&&!replay&&!offline)?(performance.now()-at)/1000:0);
  $('time').textContent=clock(total);
  if(active && steps[run.events.length]){
    const prev=run.events.at(-1)?.at||0;
    steps[run.events.length].querySelector('time').textContent=clock(Math.max(0,total-prev))
  }
}
setInterval(tick,100);
function render(){
  const active=run.status==='running', ok=run.status==='verified', failed=run.status==='failed';
  document.body.className=run.status;
  setStages(selected==='latest');
  displayBlock();
  const progress=run.progress;
  const reads=active&&progress&&stages[run.events.length]?.[0]==='fetch';
  $('reads').hidden=!reads;
  if(reads){
    $('phase').textContent=progress.phase;
    $('counts').textContent=fmt(progress.accounts)+' accounts  ·  '+fmt(progress.slots)+' storage reads'
  }
  $('block').disabled=active||!!replay;
  $('instance').textContent=run.host+'  ·  G4 Spot';
  $('prove').disabled=active||submitBusy||offline||!!replay||live?.status==='running';
  $('prove').innerHTML=active?'<span class="spin"></span>'+(replay?'Replaying run':stages[run.events.length]?.[1]||'Finishing') :icon('play')+(selected==='latest'?'Prove latest block':ok?'Prove again':failed?'Retry proof':'Prove block');
  $('replayRun').disabled=!ok&&!replay;
  $('replayRun').innerHTML=icon(replay?'close':'replay')+(replay?'Exit replay':'Replay');
  steps.forEach((button,i)=>{
    const done=event(i),current=i===run.events.length;
    const mode=done?'done':current&&active?'active':current&&failed?'error':'wait';
    button.className='step '+mode;
    button.querySelector('.node').innerHTML=done?icon('check'):mode==='active'?'':mode==='error'?'!':String(i+1).padStart(2,'0');
    button.querySelector('small').textContent=done?describe(i,done.data):mode==='error'?'Failed · Inspect details':mode==='active'?
      (stages[i][0]==='fetch'&&reads?progress.phase:stages[i][0]==='prove'?'Awaiting the compressed proof':stages[i][2]):stages[i][2];
    button.querySelector('time').textContent=done?seconds(done.at-(run.events[i-1]?.at||0)):'';
  });
  $('status').innerHTML=icon(ok?'shield':failed?'close':replay?'replay':'timer')+
    (replay?'Replay':ok?(archived?'Saved proof':'Proof verified'):failed?'Run failed':active?'In progress':'Ready to prove');
  $('notice').hidden=!failed&&!archived;
  $('notice').textContent=failed?run.error:archived?'Viewing a saved run. Select Run history to return to the latest request.':'';
  $('artifacts').hidden=!ok;
  if(ok){
    $('runid').textContent=new Date(run.started*1000).toLocaleString('en-GB',{dateStyle:'medium',timeStyle:'medium'});
    $('downloads').replaceChildren();
    [['proof.bin','SP1 proof',bytes(byName('prove').data.bytes),'cube'],['report.json','Attestation',byName('attest').data.checks.length+' checks','shield'],
     ['receipt.json','Signed receipt','JSON','file'],['header.json','Block header','JSON','file']].forEach(([file,label,size,sym])=>{
       const a=download(file,label);
       a.className='file';a.innerHTML=icon(sym)+'<span class="caption"><strong>'+label+'</strong><small>'+size+'</small></span>'+icon('down');
       $('downloads').append(a)
     })
  }
  tick()
}
function show(record){
  run=record; selected=record.latest?'latest':record.block;elapsed=record.elapsed;at=performance.now();render()
}
function selectBlock(number){
  clearInterval(replay); replay=0; archived=false;
  if(number===(live.latest?'latest':live.block))show(live);
  else show({host:live.host,instance:live.instance,status:'idle',events:[],elapsed:0,block:number})
}
$('block').onchange=e=>selectBlock(e.target.value==='latest'?'latest':Number(e.target.value));
function connected(ok){
  offline=!ok;
  $('local').innerHTML=ok?'<i></i>Client connected':'Client offline';
  $('local').style.color=ok?'':'#ff9ab1';
  if(!ok)$('prove').disabled=true
}
async function poll(){
  clearTimeout(timer);
  const epoch=++generation;
  try{
    const response=await fetch('/api/state',{cache:'no-store'});
    if(!response.ok)throw Error();
    const next=await response.json();
    if(epoch!==generation)return;
    const fresh=!live||next.id!==live.id||next.status!==live.status||offline;
    live=next;connected(true);
    if(!blocks.length){
      blocks=live.blocks;
      $('block').add(new Option('Latest mainnet block','latest'));
      for(const b of blocks)$('block').add(new Option('Block '+fmt(b.number),Number(b.number)))
    }
    if(!archived&&!replay&&(fresh||live.status==='running'))show(live);
  }catch(error){console.error(error);if(epoch===generation)connected(false)}
  if(epoch===generation)timer=setTimeout(poll, live?.status==='running'?550:3000)
}
$('prove').onclick=async()=>{
  if(submitBusy||!selected)return;
  submitBusy=true;clearTimeout(timer);generation++;$('prove').disabled=true;
  try{
    const r=await fetch('/api/prove',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({block:selected})});
    if(!r.ok)throw Error(r.status===409?'A proof is already in progress':'Request rejected');
    live=await r.json();archived=false;show(live)
  }catch(e){toast(e.message)}
  finally{submitBusy=false;poll()}
};
let original;
function endReplay(){
  clearInterval(replay);replay=0;show(original)
}
$('replayRun').onclick=()=>{
  if(replay)return endReplay();
  original=run;
  const start=performance.now();
  // A condensed walkthrough. Show original timestamps and label it as a replay.
  replay=setInterval(()=>{
    const index=Math.floor((performance.now()-start)/1450);
    if(index>=stages.length)return endReplay();
    const fraction=((performance.now()-start)%1450)/1450, from=original.events[index-1]?.at||0;
    const time=from+fraction*(original.events[index].at-from);
    if(!run||run.events.length!==index)show({...original,events:original.events.slice(0,index),status:'running',elapsed:time});
    elapsed=time;tick()
  },80)
};
const body=$('content');
function drawer(title){
  $('heading').textContent=title;body.replaceChildren();
  if(!$('panel').open)$('panel').showModal();
  $('panel').scrollTop=0;
}
function add(tag,text){
  const el=document.createElement(tag); el.textContent=text;body.append(el);return el
}
function field(label,value){
  const list=add('dl','');
  for(const [tag,v] of [['dt',label],['dd',value]]){
    const el=document.createElement(tag); el.textContent=v;list.append(el)
  }
}
function entry(title,fn,sym='next'){
  const el=add(fn?'button':'div','');el.className='entry';
  el.innerHTML=icon(sym)+'<span></span>';el.querySelector('span').textContent=title;
  if(fn)el.onclick=fn;
}
function download(name,label){
  const a=document.createElement('a');a.href='/runs/'+run.id+'/'+name;a.download=name;a.className='link';a.textContent=label;
  a.insertAdjacentHTML('beforeend',icon('down'));return a
}
function openStep(i){
  const [,title,,explainer]=stages[i], e=event(i);
  drawer(title);add('p',explainer);
  if(!e){
    if(run.status==='failed' && run.events.length===i)add('p',run.error);
    else if(stages[i][0]==='fetch'&&run.progress){
      field("Phase",run.progress.phase);
      field("Account reads",fmt(run.progress.accounts));
      field("Storage reads",fmt(run.progress.slots));
    }
    else add('p',run.status==='running'&&run.events.length===i?'In progress':'No result for this step yet.');
    return;
  }
  const data=e.data;
  field('Completed after',seconds(e.at));
  const name=stages[i][0];
  if(name==='attest'){
    field('Session ID',data.session);
    field('NVIDIA driver',data.gpu.driver_reference);
    field('NVIDIA firmware',data.gpu.vbios_reference);
    add('h3',data.checks.length+' checks passed');
    for(const test of data.checks)entry(test.name,null,'check');
  }else{
    const values={
      pin:()=>[['Height',fmt(data.number)],['Block hash',data.hash],['Parent hash',data.parentHash],['Block time',new Date(Number(data.timestamp)*1000).toISOString()]],
      fetch:()=>[['Account reads',fmt(data.accounts)],['Storage reads',fmt(data.slots)],['State root',data.stateRoot]],
      execute:()=>[['Upstream program','succinctlabs/rsp · d2dfebff15a4ea101eab9110a2cf95570ad2b4a1'],['SP1 cycles',fmt(data.cycles)],['Input size',bytes(data.bytes)],['Witness SHA-256',data.witness],['Executed hash',data.hash]],
      tls:()=>[['Protocol',data.protocol],['Cipher',data.cipher],['Certificate SHA-256',data.certificate],['Portal signature',data.signature],['Request nonce',data.nonce]],
      prove:()=>[['Request','POST /prove'+(run.latest?'/ethereum':'')+' · '+fmt(run.block)],['Proof size',fmt(data.bytes)+' bytes'],['Request nonce',data.nonce]],
      receipt:()=>[['Domain',data.payload?.domain],['Session ID',data.payload?.session],['Nonce',data.payload?.nonce],['Proof SHA-256',data.payload?.proof],...(run.latest?[['Block hash',data.payload?.blockHash],['Witness SHA-256',data.payload?.witness]]:[]),['Signature',data.signature]],
      verify:()=>[['SP1 verification key',data.key],['Local verifier',data.output]],
      header:()=>[['Block hash',data.hash],['State root',data.stateRoot],['Transactions root',data.transactionsRoot],['Receipts root',data.receiptsRoot]]
    };
    for(const [label,value] of values[name]())field(label,value)
  }
  if(run.status==='verified')body.append(download(({pin:'header.json',attest:'report.json',tls:'binding.json',prove:'proof.bin',receipt:'receipt.json',header:'header.json'})[name]||'run.json','Download evidence'))
}
$('details').onclick=()=>{
  drawer('Evidence');
  if(run.id)field('Run',run.id);
  stages.forEach((stage,i)=>entry(stage[1],()=>openStep(i),event(i)?'check':'next'));
  if(run.status==='verified')body.append(download('run.json','Download complete timeline'))
};
$('scope').onclick=()=>{
  drawer('What does this prove?');
  add('h3','Ethereum execution');add('p',stages.at(-1)[3]);
  if(selected==='latest')add('p','The live workflow uses upstream succinctlabs/rsp at d2dfebff with SP1 6.10.0. The local client selects mainnet and prepares public data through its configured RPC. The hardware report and signed receipt link this request to the deployed worker.');
  else add('p','The historical workflow uses two public Ethereum mainnet inputs and a precompiled RSP guest from melynx/sp1 at revision f782d4ed. The local SP1 verifier checks that specific program. The transaction count comes from the public block record.');
  add('h3','Hardware and transport');add('p',standard[0][3]);add('p',standard[1][3]);
  add('h3','Replay');add('p','Replay condenses saved events into a walkthrough. The clock displays the original timings. Prove latest block fetches a new head every time.')
};
$('machine').onclick=()=>{
  drawer('Prover connection');
  field('Atakit instance',live.instance);field('Mutual TLS endpoint','https://'+live.host+':8443/prove'+(selected==='latest'?'/ethereum':''));
  field('Client',location.host+' · Private keys stay on the dashboard host');
  field('Deployment','Automata Linux v0.4.2 · G4 Spot · AMD SEV · NVIDIA RTX PRO 6000');
  field('Verification','Local trust packs · Atakit v0.8.2');
  if(byName('attest'))entry('Inspect the session',()=>openStep(stages.indexOf(standard[0])))
};
$('history').onclick=async()=>{
  drawer('Run history');
  entry('Return to latest request',()=>{archived=false;clearInterval(replay);replay=0;show(live);$('panel').close()});
  try{
    const r=await fetch('/api/history');if(!r.ok)throw Error();
    const records=await r.json();
    if(!records.length)add('p','Completed proofs will appear here.');
    for(const item of records)entry('Block '+fmt(item.block)+' · '+new Date(item.started*1000).toLocaleString()+' · '+seconds(item.elapsed),async()=>{
      const res=await fetch('/runs/'+item.id+'/run.json');if(!res.ok)return toast('Run unavailable');
      clearInterval(replay);replay=0;archived=true;show(await res.json());$('panel').close()
    },'shield')
  }catch{add('p','Run history is unavailable.')}
};
$('dismiss').onclick=()=>$('panel').close();
$('panel').onclick=e=>{if(e.clientX<$('panel').getBoundingClientRect().left)$('panel').close()};
poll();
