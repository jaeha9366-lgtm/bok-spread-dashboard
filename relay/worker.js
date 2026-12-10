/* FOI 대시보드 중계 서버 (Cloudflare Worker)
 *  /upload          주간 동향 엑셀 업로드 (대시보드 → bok-spread-dashboard/trend_inputs)
 *  /status          주간 동향 자동 작성 진행 상황
 *  /kofia           금융투자협회 시가평가수익률 조회 중계 (해외 IP 차단 회피, 서울 인근 실행)
 *  /kdicfoi/upload  kdicfoi.github.io 업로드 사이트 → 운용사 일일 매매내역(엑셀·PDF)을 보고서 키로 암호화해 kdicfoi 저장소에 저장
 *  /kdicfoi/notify  업로드 완료 → bok-spread-dashboard 위탁운용 보고서 갱신 실행(repository_dispatch)
 *  /kdicfoi/status  보고서 갱신 진행 상황
 * Secrets (wrangler secret put):
 *   GH_TOKEN          bok-spread-dashboard 용 Fine-grained 토큰 (Contents: RW, Actions: R)
 *   UPLOAD_PASSWORD   대시보드(주간 동향) 업로드 비밀번호
 *   REPORT_KEY        보고서 암호화 키(base64, REPORT_PASSWORD → PBKDF2 결과)
 *   KDICFOI_TOKEN     kdicfoi/kdicfoi.github.io 용 Fine-grained 토큰 (Contents: RW)
 *   KDICFOI_PASSWORD  kdicfoi 업로드 사이트 비밀번호
 */
const OWNER = 'jaeha9366-lgtm', REPO = 'bok-spread-dashboard', BRANCH = 'main', WF = 'update_trends.yml';
const K_OWNER = 'kdicfoi', K_REPO = 'kdicfoi.github.io';
const ORIGINS = ['https://jaeha9366-lgtm.github.io', 'https://kdicfoi.github.io', 'null', 'http://localhost:8000', 'http://127.0.0.1:8000'];
const MAX_B64 = 8 * 1024 * 1024; // 약 6MB 파일

function corsHeaders(req) {
  const o = req.headers.get('Origin') || '';
  return {
    'Access-Control-Allow-Origin': ORIGINS.includes(o) ? o : ORIGINS[0],
    'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
    'Access-Control-Allow-Headers': 'Content-Type',
    'Access-Control-Max-Age': '86400',
    Vary: 'Origin',
  };
}

async function ghApi(token, owner, repo, path, opts = {}) {
  return fetch(`https://api.github.com/repos/${owner}/${repo}${path}`, {
    method: opts.method || 'GET',
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: 'application/vnd.github+json',
      'X-GitHub-Api-Version': '2022-11-28',
      'User-Agent': 'foi-relay',
      ...(opts.body ? { 'Content-Type': 'application/json' } : {}),
    },
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
}
const gh = (env, path, opts) => ghApi(env.GH_TOKEN, OWNER, REPO, path, opts);
const kgh = (env, path, opts) => ghApi(env.KDICFOI_TOKEN, K_OWNER, K_REPO, path, opts);

async function sameSecret(a, b) {
  const enc = new TextEncoder();
  const [x, y] = await Promise.all([crypto.subtle.digest('SHA-256', enc.encode(a)), crypto.subtle.digest('SHA-256', enc.encode(b))]);
  const u = new Uint8Array(x), v = new Uint8Array(y);
  let d = 0;
  for (let i = 0; i < u.length; i++) d |= u[i] ^ v[i];
  return d === 0;
}

const b64ToBytes = (s) => Uint8Array.from(atob(s), (c) => c.charCodeAt(0));
function bytesToB64(u8) {
  let bin = '';
  for (let i = 0; i < u8.length; i += 0x8000) bin += String.fromCharCode.apply(null, u8.subarray(i, i + 0x8000));
  return btoa(bin);
}

/** report_inputs.py 와 같은 형식: "FOIENC1\n" + IV(12) + AES-GCM( 이름길이(2) + 이름 + 내용 ) */
async function encryptFOI(keyB64, name, data) {
  const nb = new TextEncoder().encode(name.normalize('NFC'));
  const plain = new Uint8Array(2 + nb.length + data.length);
  plain[0] = nb.length >> 8; plain[1] = nb.length & 255; plain.set(nb, 2); plain.set(data, 2 + nb.length);
  const key = await crypto.subtle.importKey('raw', b64ToBytes(keyB64), 'AES-GCM', false, ['encrypt']);
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const ct = new Uint8Array(await crypto.subtle.encrypt({ name: 'AES-GCM', iv }, key, plain));
  const magic = new TextEncoder().encode('FOIENC1\n');
  const out = new Uint8Array(magic.length + 12 + ct.length);
  out.set(magic, 0); out.set(iv, magic.length); out.set(ct, magic.length + 12);
  return out;
}

async function putFile(api, env, path, b64, message) {
  let sha;
  const cur = await api(env, `/contents/${path}?ref=${BRANCH}`);
  if (cur.ok) sha = (await cur.json()).sha;
  const put = await api(env, `/contents/${path}`, { method: 'PUT', body: { message, content: b64, branch: BRANCH, ...(sha ? { sha } : {}) } });
  const res = await put.json();
  if (!put.ok) throw new Error(`GitHub 저장 실패 (${put.status}) ${res.message || ''}`);
  return res;
}

export default {
  async fetch(req, env) {
    const h = corsHeaders(req);
    const json = (o, status = 200) => new Response(JSON.stringify(o), { status, headers: { ...h, 'Content-Type': 'application/json; charset=utf-8' } });
    if (req.method === 'OPTIONS') return new Response(null, { status: 204, headers: h });
    const url = new URL(req.url);
    const deny = async (msg) => { await new Promise((r) => setTimeout(r, 800)); return json({ error: msg }, 401); };
    try {
      if (!env.GH_TOKEN || !env.UPLOAD_PASSWORD) return json({ error: '중계 서버 설정(GH_TOKEN/UPLOAD_PASSWORD)이 비어 있습니다.' }, 500);

      // ---------------- 금융투자협회 조회 중계
      if (url.pathname === '/kofia' && req.method === 'POST') {
        const body = await req.text();
        if (body.length > 8000 || !body.includes('<pfmSvcName>BISBndSrtPrcSrchSO</pfmSvcName>')) return json({ error: '허용되지 않은 요청' }, 400);
        const r = await fetch('https://www.kofiabond.or.kr/proframeWeb/XMLSERVICES/', {
          method: 'POST', body,
          headers: { 'Content-Type': 'text/xml; charset=utf-8', 'User-Agent': 'Mozilla/5.0 (compatible; foi-dashboard)',
                     Referer: 'https://www.kofiabond.or.kr/websquare/websquare.html?w2xPath=/xml/main.xml' },
        });
        return new Response(await r.arrayBuffer(), { status: r.status, headers: { ...h, 'Content-Type': 'text/xml; charset=utf-8' } });
      }

      // ---------------- kdicfoi 업로드 사이트: 운용사 일일 매매내역
      if (url.pathname === '/kdicfoi/upload' && req.method === 'POST') {
        if (!env.KDICFOI_TOKEN || !env.KDICFOI_PASSWORD || !env.REPORT_KEY) return json({ error: '중계 서버 설정(KDICFOI_TOKEN/KDICFOI_PASSWORD/REPORT_KEY)이 비어 있습니다.' }, 500);
        const b = await req.json();
        if (!(await sameSecret(String(b.password || ''), env.KDICFOI_PASSWORD))) return deny('비밀번호가 올바르지 않습니다.');
        if (!/^\d{4}-\d{2}-\d{2}$/.test(b.base || '')) return json({ error: '기준일 형식이 올바르지 않습니다.' }, 400);
        const name = String(b.name || '').slice(0, 150);
        if (!/\.(xlsx|xls|xlsm|pdf)$/i.test(name)) return json({ error: '엑셀 또는 PDF 파일만 올릴 수 있습니다.' }, 400);
        if (!b.b64 || typeof b.b64 !== 'string' || b.b64.length > MAX_B64) return json({ error: '파일이 없거나 너무 큽니다(6MB 이하).' }, 400);
        const data = b64ToBytes(b.b64);
        const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', data));
        const hid = Array.from(digest.slice(0, 6), (x) => x.toString(16).padStart(2, '0')).join('');
        const day = b.base.replace(/-/g, '');
        const blob = await encryptFOI(env.REPORT_KEY, name, data);
        const path = `uploads/${day}/${hid}.enc`;   // 파일명은 암호문 안에만 (공개 저장소)
        await putFile(kgh, env, path, bytesToB64(blob), `data: 운용사 매매내역 업로드 (${b.base})`);
        return json({ ok: true, path, id: `${day}_${hid}` });
      }
      if (url.pathname === '/kdicfoi/notify' && req.method === 'POST') {
        const b = await req.json();
        if (!(await sameSecret(String(b.password || ''), env.KDICFOI_PASSWORD || ''))) return deny('비밀번호가 올바르지 않습니다.');
        const r = await gh(env, '/dispatches', { method: 'POST', body: { event_type: 'kdicfoi-upload', client_payload: { base: String(b.base || '') } } });
        if (!r.ok) return json({ error: `보고서 갱신 요청 실패 (${r.status})` }, 502);
        return json({ ok: true, at: new Date().toISOString() });
      }
      if (url.pathname === '/kdicfoi/status') {
        const r = await gh(env, '/actions/workflows/update_report.yml/runs?per_page=1&event=repository_dispatch');
        const d = await r.json();
        if (!r.ok) return json({ error: `진행 상황 조회 실패 (${r.status})` }, 502);
        const run = (d.workflow_runs || [])[0];
        return json({ run: run ? { status: run.status, conclusion: run.conclusion, created: run.created_at } : null });
      }

      // ---------------- 주간 동향 업로드 (bok-spread-dashboard)
      if (url.pathname === '/upload' && req.method === 'POST') {
        const b = await req.json();
        if (!(await sameSecret(String(b.password || ''), env.UPLOAD_PASSWORD))) return deny('업로드 비밀번호가 올바르지 않습니다.');
        if (!/^\d{4}-\d{2}-\d{2}$/.test(b.base || '')) return json({ error: '기준일 형식이 올바르지 않습니다.' }, 400);
        if (!b.b64 || typeof b.b64 !== 'string' || b.b64.length > MAX_B64) return json({ error: '파일이 없거나 너무 큽니다(6MB 이하).' }, 400);
        const name = String(b.filename || 'data.xlsx').slice(0, 120);
        const ext = /\.xls$/i.test(name) ? 'xls' : 'xlsx';
        const id = b.base.slice(2, 4) + b.base.slice(5, 7) + b.base.slice(8, 10);
        const path = `trend_inputs/weekly/${id}.${ext}`;
        const res = await putFile(gh, env, path, b.b64, `data: 주간 동향 자료 업로드 (기준일 ${b.base}, ${name})`);
        return json({ ok: true, commit: res.commit && res.commit.sha, path });
      }
      if (url.pathname === '/status') {
        const sha = url.searchParams.get('sha') || '';
        const q = /^[0-9a-f]{7,40}$/.test(sha) ? `?head_sha=${sha}&per_page=1` : '?per_page=1';
        const r = await gh(env, `/actions/workflows/${WF}/runs${q}`);
        const d = await r.json();
        if (!r.ok) return json({ error: `진행 상황 조회 실패 (${r.status}) ${d.message || ''}` }, 502);
        const run = (d.workflow_runs || [])[0];
        return json({ run: run ? { status: run.status, conclusion: run.conclusion, url: run.html_url, created: run.created_at } : null });
      }

      return json({ ok: true, service: 'foi relay' });
    } catch (e) {
      return json({ error: String((e && e.message) || e) }, 500);
    }
  },
};
