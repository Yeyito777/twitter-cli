const __vite__mapDeps=(i,m=__vite__mapDeps,d=(m.f||(m.f=["assets/Tweet001.js","assets/Menu0001.js","assets/Unused02.js"])))=>i.map(i=>d[i]);
var a={kind:`PreloadableConcreteRequest`,params:{id:`home-q-id`,metadata:{},name:`HomeTimeline`,operationKind:`query`,text:null,providedVariables:{x:a}}};
var b={params:{id:`user-q-id`,metadata:{},name:`UserByScreenName`,operationKind:`query`,text:null}};
function t(){return import(`./Tweet001.js`),__vite__mapDeps([0,1])}
function u(){return import(`./Unused02.js`),__vite__mapDeps([2])}
var s0={params:{id:`decoy-search-id`,metadata:{},name:`SearchByRawQuery`,operationKind:`query`,text:null}};
var rt=q(`/search`)({preload:!1,validateSearch:L({q:Pn}),loader:V(sF,`loader`),head:()=>({})});var cx=1;sF=()=>T(()=>import(`./Search01.js`),__vite__mapDeps([2]));
