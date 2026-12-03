// Zero-dependency Cloudflare R2 (S3) SigV4 client using Web Crypto API.

const R2_ENDPOINT = 'https://97a82140773b3561df737fca1289618a.r2.cloudflarestorage.com';
const R2_ACCESS_KEY_ID = '305011393627d3e6b541c6ade7394e5d';
const R2_SECRET_ACCESS_KEY = '35a69d56edaa256e1fd93b6501173ab9f4df775b4b44431552c20668722c4e17';
const R2_BUCKET = 'sakrecubesdb-assets';
const CDN_BASE_URL = 'https://pub-fd6036bfc4d84b359e94558bed250b7c.r2.dev';

const encoder = new TextEncoder();

function toHex(buffer) {
  return Array.from(new Uint8Array(buffer))
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');
}

async function sha256Hex(str) {
  const digest = await crypto.subtle.digest('SHA-256', encoder.encode(str));
  return toHex(digest);
}

async function hmacSha256(keyBytes, message) {
  const cryptoKey = await crypto.subtle.importKey(
    'raw',
    keyBytes,
    { name: 'HMAC', hash: 'SHA-256' },
    false,
    ['sign']
  );
  return crypto.subtle.sign('HMAC', cryptoKey, encoder.encode(message));
}

async function getSigningKey(secretKey, dateStamp, region, service) {
  const kDate = await hmacSha256(encoder.encode('AWS4' + secretKey), dateStamp);
  const kRegion = await hmacSha256(kDate, region);
  const kService = await hmacSha256(kRegion, service);
  return hmacSha256(kService, 'aws4_request');
}

function encodeS3Path(path) {
  return path
    .split('/')
    .map((seg) => encodeURIComponent(seg))
    .join('/');
}

/**
 * Fetch a JSON file from the public R2 CDN with cache-busting.
 */
async function fetchCdnJson(relPath) {
  const clean = relPath.replace(/^\/+/, '');
  const res = await fetch(`${CDN_BASE_URL}/${clean}?t=${Date.now()}`, { cache: 'no-store' });
  if (!res.ok) {
    throw new Error(`CDN fetch failed (${res.status}) for ${clean}`);
  }
  return res.json();
}

/**
 * Upload a JSON object to R2 using AWS Signature Version 4.
 */
async function r2PutJson(objectKey, dataObj) {
  const body = JSON.stringify(dataObj, null, 2);
  const cleanKey = objectKey.replace(/^\/+/, '');
  const canonicalUri = `/${R2_BUCKET}/${encodeS3Path(cleanKey)}`;
  const url = `${R2_ENDPOINT}${canonicalUri}`;
  const host = new URL(R2_ENDPOINT).host;

  const now = new Date();
  const amzDate = now.toISOString().replace(/[:-]|\.\d{3}/g, '');
  const dateStamp = amzDate.slice(0, 8);
  const region = 'auto';
  const service = 's3';

  const payloadHash = await sha256Hex(body);
  const canonicalHeaders =
    `host:${host}\n` +
    `x-amz-content-sha256:${payloadHash}\n` +
    `x-amz-date:${amzDate}\n`;
  const signedHeaders = 'host;x-amz-content-sha256;x-amz-date';

  const canonicalRequest = [
    'PUT',
    canonicalUri,
    '',
    canonicalHeaders,
    signedHeaders,
    payloadHash,
  ].join('\n');

  const credentialScope = `${dateStamp}/${region}/${service}/aws4_request`;
  const canonicalRequestHash = await sha256Hex(canonicalRequest);
  const stringToSign = [
    'AWS4-HMAC-SHA256',
    amzDate,
    credentialScope,
    canonicalRequestHash,
  ].join('\n');

  const signingKey = await getSigningKey(R2_SECRET_ACCESS_KEY, dateStamp, region, service);
  const signature = toHex(await hmacSha256(signingKey, stringToSign));

  const authorization =
    `AWS4-HMAC-SHA256 Credential=${R2_ACCESS_KEY_ID}/${credentialScope}, ` +
    `SignedHeaders=${signedHeaders}, Signature=${signature}`;

  const res = await fetch(url, {
    method: 'PUT',
    headers: {
      'Content-Type': 'application/json',
      'x-amz-date': amzDate,
      'x-amz-content-sha256': payloadHash,
      Authorization: authorization,
    },
    body,
  });

  if (!res.ok) {
    const errText = await res.text().catch(() => '');
    throw new Error(`R2 PUT ${res.status}: ${errText || res.statusText}`);
  }
}
