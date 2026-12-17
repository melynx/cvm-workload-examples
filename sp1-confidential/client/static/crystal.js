// The moving light is decorative. Only client events change the verification trail.
(() => {
  const canvas = document.querySelector('#art'), c = canvas.getContext('2d');
  const toggle = document.querySelector('#motion');
  let moving = !matchMedia('(prefers-reduced-motion: reduce)').matches, t=0, last=0, frame;
  let seed=47;
  const rand=()=>((seed=seed*16807%2147483647)/2147483647);
  const stars=Array.from({length:310},()=>[rand(),rand(),rand(),rand()*6.28]);
  const pi=Math.PI;
  function line(points,color,width=1,fill=false) {
    c.beginPath(); points.forEach(([x,y])=>c.lineTo(x,y));
    if(fill){ c.closePath(); c.fillStyle=color; c.fill(); }
    else{ c.strokeStyle=color; c.lineWidth=width; c.stroke(); }
  }
  function glow(x,y,size,color) {
    const g=c.createRadialGradient(x,y,0,x,y,size);
    g.addColorStop(0,color);g.addColorStop(1,'rgba(31,42,240,0)');
    c.fillStyle=g; c.fillRect(x-size,y-size,size*2,size*2);
  }
  function face(a,b,d,colors,edge){
    const g=c.createLinearGradient(a[0],a[1],(b[0]+d[0])/2,(b[1]+d[1])/2);
    colors.forEach((v,i)=>g.addColorStop(i/(colors.length-1),v));
    line([a,b,d],g,1,true);
    const mix=(p,q,k)=>[p[0]+(q[0]-p[0])*k,p[1]+(q[1]-p[1])*k];
    for(let i=1;i<14;i++){
      line([mix(a,b,i/14),mix(a,d,i/14)],'#c6ecff30',.45);
      line([mix(a,b,i/14),mix(d,b,i/14)],'#edefff29',.45);
      line([mix(a,d,i/14),mix(b,d,i/14)],'#cdeeff21',.45);
    }
    line([a,b,d,a],edge,1.15);
  }
  function render(){
    const w=canvas.clientWidth,h=canvas.clientHeight;
    const d=Math.min(2,window.devicePixelRatio||1);
    if(canvas.width!==Math.round(w*d)||canvas.height!==Math.round(h*d)){
      canvas.width=Math.round(w*d);canvas.height=Math.round(h*d);
    }
    c.setTransform(d,0,0,d,0,0);c.clearRect(0,0,w,h);
    const s=Math.min(h/318,w/435);
    c.translate(w/2,h*.5);
    glow(0,15,h*.63,'#774bff55');
    glow(-w*.42,-h*.1,w*.34,'#413ca02c');
    // Perspective lines and a fine field of drifting points.
    for(let i=-19;i<=19;i++)line([[i*8,10],[i*59,h*.52]],'#8271ff24',.65);
    for(let j=0;j<15;j++){
      const y=14+Math.pow(j/14,2)*h*.45;
      line([[-w/2,y],[w/2,y]],'#9688ff1e',.7);
    }
    for(const [x,y,v,p] of stars){
      const a=.48+.45*Math.sin(t*.65+p);
      c.fillStyle='rgba(190,191,255,'+(a*v)+')';
      const X=(x-.5)*w,Y=((y+t*.009*v)%1-.5)*h;
      c.fillRect(X,Y,v*1.8,v*1.8);
      if(v>.965) {glow(X,Y,7,'#989aff88');line([[X-3,Y],[X+4,Y]],'#afaaff73',.7)}
    }
    c.scale(s,s);
    const active=document.body.classList.contains('running');
    const mint=document.body.classList.contains('verified');
    glow(0,101,80,'#7563ffad');
    for(let i=0;i<8;i++){
      const r=[46,68,75,109,124,164,209,273][i], k=.235;
      const y=105-(i>4?12:0);
      c.lineWidth=i===2?1.35:.8;
      c.strokeStyle=['#e6dcff77','#bbaeffab','#9183ffd0','#7576f199','#9892ff55','#a694ff60','#9687ff54','#776ed93f'][i];
      c.beginPath();c.ellipse(0,y,r,r*k,0,0,2*pi);c.stroke();
      for(let j=0;j<3;j++){
        const rot=t*(active?1.3:.4)*(i%2?1:-1)+i*2.7+j*2.094;
        const x=r*Math.cos(rot), yy=y+k*r*Math.sin(rot);
        const col=mint&&i%3===0?'#67ffdf':'#cac0ff';
        c.strokeStyle=col;c.beginPath();c.ellipse(0,y,r,r*k,0,rot-.18,rot);c.stroke();
        glow(x,yy,9,col+'8a');c.fillStyle='#fcfbff';c.beginPath();c.arc(x,yy,i%3===0?2.3:1.35,0,2*pi);c.fill()
      }
    }
    c.save();c.scale(1,.12);glow(0,850,144,'#c9baff');glow(0,850,47,'#ffffff');c.restore();
    for(let i=0;i<78;i++){
      const [x,y,v]=stars[i], xx=(x-.5)*178, yy=100-((y+t*.09)%1)*146;
      line([[xx,yy],[xx,yy+v*16]],'rgba(169,158,255,'+(v*.31)+')',.8)
    }
    // Six polished facets with a gently shifting viewing angle.
    c.translate(0,-12+Math.sin(t*1.15)*4);
    let dx=9*Math.sin(.66*t+.25);
    const top=[0,-105],left=[-60,0],right=[60,0],ridge=[-dx,-24],tip=[dx,35];
    c.shadowBlur=22;c.shadowColor='#8867ff';
    line([top,left,tip,right],'#8065ff',1,true);
    c.shadowBlur=0;
    face(top,left,ridge,['#ffffff','#bddbff','#9585ff','#705ce1'],'#e1e3ff');
    face(top,right,ridge,['#c7e5ff','#8b84fe','#6c48e9','#372799'],'#c6baff');
    face(left,tip,ridge,['#ddd4ff','#9e8eff','#453ac3'],'#c1aaff');
    face(right,tip,ridge,['#b799ff','#6741dc','#29206f'],'#ad99ff');
    const bottom=[0,104],mid=[dx,48],bl=[-60,13],br=[60,13];
    face(bottom,bl,mid,['#fff','#b6d5ff','#a590ff','#6e50f3'],'#eee5ff');
    face(bottom,br,mid,['#ccccff','#9977ff','#4926b0','#3d29aa'],'#a996ff');
    line([top,tip],'#e0e6ff99',1);
    line([top,left,tip,right,top],'#e3e6ffb8',1.25);
    for(const [x,y] of [top,left,tip,bottom,br,mid]){
      glow(x,y,17,'#b9a2ffbd');glow(x,y,5,'#fff');
    }
    c.save();c.scale(1,.055);glow(tip[0],tip[1]/.055,90,'#efe9ffb0');c.restore();
  }
  function animate(now){
    if(now-last>31){t+=Math.min(.05,(now-last)*.001);last=now;render()}
    if(moving)frame=requestAnimationFrame(animate)
  }
  function update(){
    cancelAnimationFrame(frame);
    toggle.innerHTML='<svg><use href="#'+(moving?'pause':'play')+'"/></svg>';
    toggle.setAttribute('aria-label',(moving?'Pause':'Play')+' animation');
    render(); if(moving)frame=requestAnimationFrame(animate);
  }
  new ResizeObserver(render).observe(canvas);
  toggle.onclick=()=>{ moving=!moving;update() };update()
})();
