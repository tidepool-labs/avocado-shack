const colors = [
  ['Paper','#F7F2E7','62%','Page and text field backgrounds'],
  ['Crate','#ECE6D8','21%','Quiet pickup panels and grouped areas'],
  ['Forest','#1F4538','12%','Body text, price and primary buttons'],
  ['Soil','#8E3829','3%','Focus, sold-out and error text'],
  ['Twine','#857A65','2%','Control boundaries and separators']
];
const pairs = [
  ['Forest','Paper','Body, product price and links'],
  ['Paper','Forest','Primary button label'],
  ['Forest','Crate','Pickup and summary panels'],
  ['Soil','Paper','Error, sold out, and focus ring'],
  ['Soil','Crate','Error and focus on tinted panels'],
  ['Twine','Paper','Control boundary on page'],
  ['Twine','Crate','Control boundary on panel']
];
function luminance(hex) {
  const linear = hex.slice(1).match(/../g).map(s => parseInt(s,16) / 255).map(c => c<=.04045 ? c/12.92 : ((c+.055)/1.055)**2.4);
  return linear[0]*.2126 + linear[1]*.7152 + linear[2]*.0722;
}
const hex = name => colors.find(c=>c[0]===name)[1];
function ratio(fg,bg) {
  const [light,dark]=[luminance(hex(fg)),luminance(hex(bg))].sort((a,b)=>b-a);
  return ((light+.05)/(dark+.05)).toFixed(2);
}
document.querySelector('#quick-colors').innerHTML=colors.map(([name,value])=>`<div><span style="background:${value}"></span><b>${name}</b><small>${value}</small></div>`).join('');
document.querySelector('#colors').innerHTML=colors.map(([name,value,share,job])=>`<div><span style="background:${value}"></span><b>${name} · ${value}</b><small>${share} · ${job}</small></div>`).join('');
document.querySelector('#contrast').innerHTML=pairs.map(([fg,bg,use])=>`<div><dt>${fg} / ${bg} <b>${ratio(fg,bg)}:1</b></dt><dd>${use}</dd></div>`).join('');
document.querySelector('#space-scale').innerHTML=[4,8,12,16,24,32,48].map(n=>`<span><i style="width:${n}px"></i>${n}</span>`).join('');
