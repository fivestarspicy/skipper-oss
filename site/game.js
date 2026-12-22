// the football game in the demo: 16-bit, 320x180, all drawn here. No real footage, because of what it costs.
// SkipperGame.draw(ctx, t, {score, secs}) draws the play at t seconds: snap at 0.5, touchdown at 4.85,
// celebration until about 7. Below 0 the teams just wait at the line.
window.SkipperGame=(function(){
let x;
const F=(col,X,Y,w,h)=>{x.fillStyle=col;x.fillRect(Math.round(X),Math.round(Y),w,h)};
const cl=(v,a=0,b=1)=>Math.max(a,Math.min(b,v)),lerp=(a,b,k)=>a+(b-a)*k;
let seed=1;const rnd=()=>(seed=(seed*16807)%2147483647)/2147483647;
// sprites: one char per pixel. h helmet, H helmet shine, m mask, s skin, j jersey, J jersey shade, p pants, P pants shade, k shoe, o outline, n number, b ball
const RUN=[[
"....ooooo.....","...ohHhhho....","...ohhhhhhm...","...ohhhhssmm..","...ohhhhsmsm..","....oohsso....","..oojjjjjoo...",".ojjjnjnjjjo..",".osojnjnjjoso.",".oso.jjjjjosso","..o.ojjjjJo.o.","....opppppo...","...oppppPPo...","..oppPo.oppo..",".oppo....oppo.",".osso.....osso","okko......okk.",".oo........oo."],[
"....ooooo.....","...ohHhhho....","...ohhhhhhm...","...ohhhhssmm..","...ohhhhsmsm..","....oohsso....","...ojjjjjo....","..ojjnjnjjo...","..ojjnjnjso...","..ossjjjsso...","...oojjjJo....","....opppppo...","....oppppPo...","....oppoppo...","...oppo.opo...","...osso.oso...","....okkookko..",".....oo..oo..."],[
"....ooooo.....","...ohHhhho....","...ohhhhhhm...","...ohhhhssmm..","...ohhhhsmsm..","....oohsso....","..oojjjjjo....",".ojjjnjnjjoo..","ossojnjnjjjso.","oso.jjjjjjosso",".o..ojjjJo.oo.","....opppppo...","....oPPpppo...","...oPPooppo...","..oPPo.oppo...",".osso...osso..",".okko...okkk..","..oo.....ooo.."]];
const BLOCK=[[
"......ooooo...",".....ohHhhho..",".....ohhhhhhm.",".....ohhhhssmm",".....ohhhhsmsm","...ooojhsso...","..ojjjjjjjooo.",".ojjnjnjjjjsso",".ojjnjnjjoooo.",".ojjjjjjjsso..","..ojjjJJooo...","..oppppPo.....",".oppppppo.....",".oppo.oppo....","oppo...oppo...","osso....osso..","okko....okkk..",".oo......ooo.."]];BLOCK.push(["..............",...BLOCK[0].slice(0,13),BLOCK[0][14],BLOCK[0][15],BLOCK[0][16],BLOCK[0][17]]);
const UP=["osso.....osso","oso.......oso","ojo.ooooo.ojo","ojoohHhhhoojo","ojjohhhhhhojo",".ojohhhhssmo.",".ojohhhhsmso.","..ooohhssooo.","..ojjjjjjjo..","...ojnjnjo...","...ojnjnjo...","...ojjjjJo...","...opppppo...","..opppoppo...","..oppo.oppo..","..osso.osso..","..okko.okkko.","...oo...ooo.."];
const PAL={R:{h:'#d8232f',H:'#ff8f86',j:'#d8232f',J:'#98131f',n:'#fff',p:'#f1ead8',P:'#bdb39c'},B:{h:'#2b4bd0',H:'#9db4ff',j:'#f5f3ec',J:'#b9bccb',n:'#2b4bd0',p:'#2b4bd0',P:'#1a2f8a'}};
const COM={s:'#c07a4a',m:'#e8e8e8',k:'#26232b',o:'#17131c',b:'#8a4a1c'};
function spr(S,X,Y,team,flip,skin){X=Math.round(X);Y=Math.round(Y);const w=Math.max(...S.map(r=>r.length));
 x.fillStyle='rgba(6,30,10,.45)';x.fillRect(X-6,Y-1,13,3);x.fillRect(X-4,Y-2,9,5);
 S.forEach((r,j)=>{for(let i=0;i<r.length;i++){const ch=r[i];if(ch==='.')continue;x.fillStyle=ch==='s'&&skin?skin:(PAL[team][ch]||COM[ch]);x.fillRect(X+(flip?w-1-i:i)-(w>>1),Y-S.length+1+j,1,1)}})}
const SK=['#c07a4a','#8a5230','#e0a878','#6d3f26'];
// tiny 3x5 font
const G={A:'757555',B:'656560',C:'344430',D:'655560',E:'746470',F:'746440',G:'345530',H:'557550',I:'722270',J:'111530',K:'556550',L:'444470',M:'577550',N:'655550',O:'755570',P:'757440',Q:'755610',R:'756550',S:'342160',T:'722220',U:'555570',V:'555520',W:'557750',X:'552550',Y:'552220',Z:'712470',0:'755570',1:'262270',2:'713470',3:'717170',4:'557110',5:'746160',6:'747570',7:'711110',8:'757570',9:'757170',':':'020200','.':'000020',',':'000240','&':'252530',"'":'220000','!':'222020','?':'712020','-':'007000','*':'525000',' ':'000000'};
const WIDE={N:[4,[9,13,11,9,9]],W:[5,[17,17,21,27,17]],M:[5,[17,27,21,17,17]]};
const gw=ch=>WIDE[ch]?WIDE[ch][0]:3;
function txt(s,X,Y,col,sc=1,sh){const put=(o,cc)=>{x.fillStyle=cc;let q=X+o;for(const ch of String(s).toUpperCase()){const w=gw(ch),g=G[ch==='$'?'S':ch]||G[' '];
 if(ch==='$'){x.fillRect(q+sc,Y+o-sc,sc,sc);x.fillRect(q+sc,Y+o+5*sc,sc,sc)}
 for(let r=0;r<5;r++){const v=WIDE[ch]?WIDE[ch][1][r]:parseInt(g[r],8);for(let b=0;b<w;b++)if(v&(1<<(w-1-b)))x.fillRect(q+b*sc,Y+o+r*sc,sc,sc)}q+=(w+1)*sc}};if(sh)put(sc,sh);put(0,col)}
const tw=(s,sc=1)=>([...String(s).toUpperCase()].reduce((a,ch)=>a+gw(ch)+1,0)-1)*sc;
const crowd=[];for(let r=0;r<6;r++)for(let i=0;i<150;i++)crowd.push([i*5+(r%2)*2,r*6,['#d8232f','#2b4bd0','#e9e2cf','#f2b83a','#4c4a66','#6b5a7c','#3a7d5b'][rnd()*7|0],SK[rnd()*4|0],rnd()]);
const mow=['#2f8f3e','#38a049'],YD=11; // px per yard
function draw(ctx,t,{score=17,secs=252}={}){
 x=ctx;
 // story: snap .5, throw 1.9, catch 3.0, run, end zone 4.3, dance to 6
 const snap=.5,thr=1.9,cat=3.0,td=4.85;
 const qb=t<snap?60:lerp(60,28,cl((t-snap)/1.0));const wrX=u=>u<snap?70:70+(u-snap)*(u<cat?92:88);const wx=Math.min(wrX(t),wrX(td)+Math.max(0,t-td)*14*(t<td+.4));
 let cam=lerp(-52,0,0);const f=t<thr?-40:lerp(-40,wrX(t)-150,(k=>k*k*(3-2*k))(cl((t-thr)/1.0)));cam=Math.min(f,wrX(td)-190);
 // sky / stands
 F('#1a1830',0,0,320,60);const sx=-cam*.55;
 for(const[a,b,j,s,q]of crowd){const X=((a+sx)%750+750)%750-20;if(X>324)continue;const cheer=t>td-.2?Math.abs(Math.sin(t*9+q*9))*4:(Math.sin(t*3+q*20)>.93?1:0),Y=9+b-cheer;F(s,X+1,Y,2,2);F(j,X,Y+2,4,4);if(t>td&&q>.5){F(s,X-1,Y-1,1,3);F(s,X+4,Y-1,1,3)}}
 F('#0f1a38',0,44,320,12);F('#223a78',0,44,320,1);
 const sg='REAL FOOTAGE COSTS $110 BILLION   ';const W=tw(sg)+4;for(let i=-1;i<6;i++){const X=((sx*1.0+i*W)%(W*5)+W*5)%(W*5)-W;txt(sg,Math.round(X),48,i%2?'#ffd34d':'#ffffff')}
 // field, slight slant like the old games
 for(let y=56;y<180;y++){const k=(y-56)/124,sl=(k-.5)*-46;for(let i=-3;i<30;i++){const a=(i*5*YD-cam)+sl;if(a>320||a+5*YD<0)continue;F(i>=8&&i<10?'#a5202c':i>=10?'#3a4a3e':mow[(i&1)],a,y,5*YD+1,1)}
  for(let i=-3;i<=10;i++){const a=Math.round(i*5*YD-cam+sl);F('#e8f2e2',a,y,i==8||i==10?3:1,1)}
  if(k>.30&&k<.33||k>.68&&k<.71||k<.03||k>.97)for(let i=-15;i<40;i++)F('#cfe5c8',i*YD-cam+sl,y,2,1)}
 const los=70,fd=70+YD*7;for(let y=56;y<180;y++){const sl=((y-56)/124-.5)*-46;F('#3f7bff',los+4-cam+sl,y,2,1);F('#ffd21f',fd-cam+sl,y,2,1)}
 for(let i=-2;i<8;i+=2){const n=[50,40,30,20,10][i/2+1];const Y=150,sl=((Y-56)/124-.5)*-46;txt(n,Math.round(i*5*YD-cam+sl-7),Y,'#dcefd6',2)}
 {x.save();x.translate(Math.round(8*5*YD-cam)+22,104);txt('DUL',0,0,'#d98a8a',5);x.restore()}
 const P=[];const at=(S,X,Y,tm,fl,i)=>P.push([S,X,Y,tm,fl,i]);const fr=(sp,o=0)=>RUN[Math.floor(t*sp+o)%3];const bf=o=>BLOCK[(Math.floor(t*6+o)&1)*(t>snap)];
 const push=t<snap?0:Math.sin(t*5)*2+cl((t-snap)/3)*-7;
 [84,97,110,123,136].forEach((Y,i)=>at(bf(i),62+push+Math.sin(t*7+i*2)*(t>snap),Y,'R',0,i));
 [88,103,118,133].forEach((Y,i)=>at(bf(i+1),80+push+Math.sin(t*7+i*2+1)*(t>snap),Y,'B',1,i+1));
 at(t<snap?BLOCK[0]:t<snap+1?fr(9):t<thr+.25?RUN[2]:RUN[1],qb,111,'R',0,2);
 at(t<snap?RUN[1]:fr(9,1),t<snap?38:38+Math.min(60,(t-snap)*40),t<snap?128:128+Math.min(34,(t-snap)*24),'R',0,1);
 // receiver
 const wy=t<snap?80:lerp(80,92,cl((t-1)/2));
 if(t>td+.35){const j=Math.abs(Math.sin((t-td)*8))*7;at(UP,wx,wy-j,'R',0,0)}else at(t<snap?RUN[1]:fr(11),wx,wy,'R',0,0);
 // the defence: one falls over, one runs the wrong way
 const cb=t<snap?98:Math.max(98,wrX(t)-lerp(-8,16,cl((t-1.2)/1.6)));
 if(t<3.35)at(t<snap?RUN[1]:fr(10,1),cb,wy+9,'B',t<1,3);
 at(t<1.2?RUN[1]:fr(9,2),t<1.2?150:150-(t-1.2)*46,120,'B',1,0);at(t<1?RUN[1]:fr(9),t<1?190:190+(t-1)*42,150,'B',0,2);
 const sfx=t<2.2?270:Math.min(wrX(3.55)+4,270+(t-2.2)*60);if(t<3.55)at(t<2?RUN[1]:fr(10),sfx,wy+4,'B',t<2.4,1);
 P.sort((a,b)=>a[2]-b[2]).forEach(p=>spr(p[0],p[1]-cam,p[2],p[3],p[4],SK[p[5]%4]));
 const down=(X,Y,t0)=>{if(t<t0)return;const k=cl((t-t0)/.3);const X2=X+k*16-cam,Y2=Y-Math.sin(k*3.14)*7;F('rgba(6,30,10,.45)',X2-9,Y,20,3);const s=RUN[0];x.save();x.translate(Math.round(X2),Math.round(Y2-4));s.forEach((r,j)=>{for(let i=0;i<r.length;i++){const ch=r[i];if(ch==='.')continue;x.fillStyle=PAL.B[ch]||COM[ch];x.fillRect(9-j,i-7,1,1)}});x.restore()};
 down(wrX(3.35)-16,wy+9,3.35);down(wrX(3.55)+4,wy+4,3.55);
 // ball
 const ball=(X,Y,r)=>{X=Math.round(X-cam);Y=Math.round(Y);F('#17131c',X-3,Y-1,7,3);F('#17131c',X-2,Y-2,5,5);F('#9a531f',X-2,Y-1,5,3);F('#fff',X-1+(r&1),Y,2,1)};
 if(t>=thr&&t<cat){const k=(t-thr)/(cat-thr),X=lerp(32,wrX(cat),k),Y=lerp(100,82,k)-Math.sin(k*3.14)*46;F('rgba(6,30,10,.4)',X-cam-2,lerp(111,wy,k),5,2);ball(X,Y,t*20|0)}else if(t<thr)ball(qb+5,103,0);else if(t<td+.35)ball(wx+4,wy-8,0);
 // score bar
 const s7=t>td+.3;F('#0c0c14',8,160,150,13);F('#a5202c',9,161,40,11);F('#1f3aa8',50,161,40,11);F('#1b1b26',91,161,40,11);F('#ffd21f',132,161,25,11);
 txt('DUL',12,164,'#fff');txt(s7?score+6:score,29,162,s7&&t<td+1.3&&Math.floor(t*8)&1?'#ffd21f':'#fff',2);txt('NRT',53,164,'#fff');txt(14,73,162,'#fff',2);
 const cs=secs;txt('3RD',93,164,'#9aa');txt(Math.floor(cs/60)+':'+String(cs%60).padStart(2,'0'),111,164,'#fff');txt(s7?'TD':'3&7',s7?141:139,164,'#111');
 if(s7){const m='TOUCHDOWN!',k=cl((t-td-.3)/.2);const X=10,Y=Math.round(lerp(-30,22,k));const cols=['#ffd21f','#fff','#ff7a3c'];txt(m,X,Y,cols[Math.floor(t*10)%3],4,'#17131c');}
}
return {draw};
})();
