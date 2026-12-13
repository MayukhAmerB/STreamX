// Built-in phone browsers and in-app browsers that play live video poorly
// (production reports, Dec 2026: VivoBrowser alone caused ~a third of all
// player restarts). Students on them are told, once, to open the class in Chrome.
const WEAK_BROWSER_MARKERS = [
  /VivoBrowser/i,
  /MiuiBrowser/i,
  /HeyTapBrowser/i,
  /UCBrowser/i,
  /FBAN|FB_IAB/,
  /Instagram/,
  /Line\//,
  /; wv\)/,
];

export function isWeakVideoBrowser(userAgent) {
  const ua = String(userAgent || "");
  return WEAK_BROWSER_MARKERS.some((pattern) => pattern.test(ua));
}

export const WEAK_BROWSER_TIP = "For smooth class video, open this page in Google Chrome.";
