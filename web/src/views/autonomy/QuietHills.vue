<template>
  <svg class="scene-art" role="presentation" aria-hidden="true" viewBox="0 0 436 172" fill="none" preserveAspectRatio="xMaxYMax meet">
    <defs>
      <linearGradient id="autumnClouds" x1="0" y1="0" x2="0" y2="1">
        <stop stop-color="var(--sky-a)" /><stop offset="1" stop-color="var(--sky-b)" />
      </linearGradient>
      <linearGradient id="autumnHaze"><stop stop-color="var(--sky-a)" /><stop offset=".55" stop-color="var(--sky-a)" stop-opacity="0" /></linearGradient>
      <g id="hillPine"><path d="M0 0V-60" stroke="currentColor" stroke-width="2.3"/><path fill="currentColor" d="M0-66l-8 22 5-2-10 18 6-2-11 18c12-1 24-1 36 0L7-30l6 2L3-46l5 2Z"/></g>
      <g id="hillCedar"><path d="M0-49v48m-8-22 8 6 7-8m-15-7 8 6 6-6" stroke="currentColor" stroke-width="2.6" stroke-linecap="round"/><path fill="currentColor" d="M-2-53c5-1 11 12 13 21 5 12 6 22-11 22-17 0-14-13-12-22 2-10 5-19 10-21Z"/></g>
    </defs>
    <rect width="436" height="172" fill="url(#autumnClouds)" />
    <circle cx="281" cy="58" r="41" fill="var(--sun-glow)" opacity=".28"/>
    <circle cx="281" cy="58" r="29" fill="var(--sun-glow)"/>
    <path d="M192 42h43m-55 5h25m115-16h34m-15 5h28M122 73h25" stroke="var(--cloud)" stroke-width="2.6" stroke-linecap="round"/>
    <path d="M156 53q5 0 8 5 3-5 8-5m16-24q4-1 7 3 2-4 6-3m163 26q6-1 9 4 2-5 8-4" stroke="var(--forest)" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>
    <path d="M0 127Q100 79 157 91t77-7q19-14 39-6c37 14 72-31 104-13 23 13 34-8 59-17v124H0Z" fill="var(--hill-far)"/>
    <path d="M0 146q134-62 201-50c52 10 80 9 111-1 40-14 67-32 124-21v98H0Z" fill="var(--hill-mid)"/>
    <path d="M15 118q60 0 100-8c67-14 127 24 176 1 50-25 94-8 145-17v78H0Z" fill="var(--meadow)"/>
    <path d="M36 133q93-17 155-8 81 10 151-11c28-9 64-19 94-13v71H0Z" fill="var(--hill-near)"/>
    <path d="M341 119c-20 12-103 10-101 22s94 9 79 31h-52c8-17-52-15-50-31s104-15 117-22Z" fill="var(--trail)" opacity=".76"/>
    <g color="var(--forest)"><use href="#hillPine" transform="translate(366 108) scale(.64)"/><use href="#hillPine" transform="translate(382 111) scale(.92)"/><use href="#hillCedar" transform="translate(300 119) scale(.62)"/></g>
    <path fill="var(--cabin)" d="M312 101l15-15 16 14v19h-31Z"/><path fill="var(--cabin-side)" d="M342 100h19v19h-19Z"/>
    <path fill="var(--roof)" d="M327 84h22l16 18h-23Z"/><path d="M309 102l18-18 17 18m0-18v-7h5v7" stroke="var(--beam)" stroke-width="3" stroke-linejoin="round"/>
    <rect x="322" y="105" width="9" height="14" rx="1" fill="var(--beam)"/><rect x="347" y="105" width="7" height="7" fill="#ffe4ac"/>
    <path d="M346 70q8-3 0-7t2-8" stroke="var(--cloud)" stroke-width="2.5" stroke-linecap="round"/>
    <path d="M297 119h69" stroke="var(--forest)" stroke-width="2.6" stroke-linecap="round"/>
    <g color="var(--forest)"><use href="#hillPine" transform="translate(146 148) scale(.67)"/><use href="#hillCedar" transform="translate(123 152) scale(.98)"/><use href="#hillPine" transform="translate(171 149) scale(.44)"/></g>
    <path d="M0 130q84 21 122 11c28-8 99 11 116 31H0Zm307 42q71-44 129-42v42Z" fill="var(--forest)"/>
    <g color="var(--forest)"><use href="#hillPine" transform="translate(408 152) scale(1.57)"/><use href="#hillPine" transform="translate(384 151) scale(.83)"/><use href="#hillPine" transform="translate(437 152) scale(1.17)"/></g>
    <path d="M348 138l37-16m-31 6v12m11-17v13m12-18v13" stroke="var(--beam)" stroke-width="2.4" stroke-linecap="round"/>
    <path d="M176 155l5-7m-2 7 10-5m159 8-3-9m6 7 3-8m8 8 6-6m45-6-6-4" stroke="var(--meadow)" stroke-width="2" stroke-linecap="round"/>
    <g fill="#f6d79a"><circle cx="363" cy="154" r="2.5"/><circle cx="331" cy="164" r="1.8"/><circle cx="188" cy="157" r="2"/><circle cx="353" cy="148" r="2"/><circle cx="385" cy="151" r="1.6"/></g>
    <rect width="436" height="172" fill="url(#autumnHaze)" />
  </svg>
</template>
<style scoped>
.scene-art {
  --sky-b:#f9edc7; --sun-glow:#f1c471; --cloud:#fff; --hill-far:#d1e2cd; --hill-mid:#a3c9b5;
  --hill-near:#70a68b; --meadow:#b6ce94; --forest:#37795e; --trail:#f0e5bc;
  --cabin:#fff6d6;--cabin-side:#e9c599; --roof:#bd7047;--beam:#715541;
  height:100%; max-width:62%; width:auto; position:absolute; right:0; bottom:0; pointer-events:none;
}
</style>
