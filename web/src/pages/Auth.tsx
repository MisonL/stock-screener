import { useEffect, useState } from "react";

export function Auth() {
  // 每 1.2 秒轮询登录状态（D25）
  const [state, setState] = useState("waiting");
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => {
    const token = new URLSearchParams(window.location.search).get("token") ?? "";
    let alive = true;
    let timer: ReturnType<typeof setInterval> | null = null;

    // **失败必须与"还没确认"分开**（2026-11-29）：原先既不 try/catch 也不查
    // `resp.ok` —— 403（token 过期）时 `body.ok` 是 undefined，页面照样显示
    // 「等待确认…」，用户不知道链接已经失效；网络错误则每 1.2 秒抛一条
    // 未捕获 rejection，而页面一直转圈。
    //
    // 另外 confirmed 之后不停表：登录页会以 1.2 秒间隔永久轮询。
    const poll = async () => {
      try {
        const resp = await fetch(`/api/auth/status?token=${encodeURIComponent(token)}`);
        if (!alive) return;
        if (!resp.ok) {
          setErr(resp.status === 403
            ? "这个登录链接已失效（一次性链接 5 分钟内有效，过期请重新发起）"
            : `校验失败：HTTP ${resp.status}`);
          if (timer) clearInterval(timer);
          timer = null;
          return;
        }
        const body = await resp.json();
        if (!alive) return;
        setErr(null);
        setState(body.ok ? "confirmed" : body.state ?? "waiting");
        if (body.ok && timer) {           // 已登录就别再轮询了
          clearInterval(timer);
          timer = null;
        }
      } catch (e) {
        if (!alive) return;
        setErr(`连不上服务：${String(e)}`);
      }
    };
    void poll();
    timer = setInterval(poll, 1200);
    return () => { alive = false; if (timer) clearInterval(timer); };
  }, []);
  return (
    <section>
      <h2>登录</h2>
      <p>{state === "confirmed" ? "已登录" : "等待确认…"}</p>
      {err && <div className="errbox" role="alert">{err}</div>}
    </section>
  );
}
