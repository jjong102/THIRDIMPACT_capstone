const API_BASE = import.meta.env.VITE_MQTT_API ?? "";

export async function fetchMqttAirQuality() {
  const response = await fetch(`${API_BASE}/api/mqtt/air-quality`);

  if (!response.ok) {
    throw new Error(`mqtt air-quality failed (${response.status})`);
  }

  return response.json();
}

export async function fetchMqttHealth() {
  const response = await fetch(`${API_BASE}/api/mqtt/health`);
  if (!response.ok) {
    throw new Error(`mqtt health failed (${response.status})`);
  }
  return response.json();
}

export async function setMqttPriority(enabled) {
  const response = await fetch(`${API_BASE}/api/mqtt/priority`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled: Boolean(enabled) }),
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok || payload?.ok === false) {
    throw new Error(payload.error || "MQTT 우선 변경에 실패했습니다");
  }
  return payload;
}

async function postDemoScent(body) {
  const response = await fetch(`${API_BASE}/api/mqtt/demo-scent`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok || payload?.ok === false) {
    throw new Error(payload.error || "시연 향 변경에 실패했습니다");
  }
  return payload;
}

/** 향을 바꾸기 직전의 화면을 고정한다. 청정이 끝난 뒤에만 무향이 된다. */
export function holdCurrentScent() {
  return postDemoScent({ holdScent: true });
}

export function releaseScentHold() {
  return postDemoScent({ releaseHold: true });
}

export function setDemoTiming(timing) {
  return postDemoScent({ timing });
}

export async function setLivingScentDemo(label, targetPercent, options = {}) {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), 8000);
  try {
    const response = await fetch(`${API_BASE}/api/mqtt/demo-scent`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        label: label ?? null,
        target: targetPercent ?? null,
        follow: Boolean(options.follow),
        button: true,
      }),
      signal: controller.signal,
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok || payload?.ok === false) {
      throw new Error(payload.error || "시연 향 변경에 실패했습니다");
    }
    return payload;
  } finally {
    window.clearTimeout(timer);
  }
}
