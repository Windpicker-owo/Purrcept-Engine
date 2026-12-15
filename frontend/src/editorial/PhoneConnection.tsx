/** 只在感官页选中手机时查询配对状态。开启扫码、换机和写入配置都需要用户操作。 */
import { useEffect, useRef, useState, type ReactElement } from "react";
import type { PanelClient } from "../client";
import type { PhonePairing, PhoneSetup } from "../model/phone";

export function PhoneConnection({
  client,
  online,
  target,
}: {
  client: PanelClient;
  online: boolean;
  target: string | undefined;
}): ReactElement {
  const [pairing, setPairing] = useState<PhonePairing | null>(null);
  const [settings, setSettings] = useState<PhoneSetup | null>(null);
  const [address, setAddress] = useState("");
  const [port, setPort] = useState("8766");
  const [editing, setEditing] = useState(false);
  const [preview, setPreview] = useState<{ id: string; url: string; create: boolean } | null>(null);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [pairError, setPairError] = useState("");
  // 写请求前后的两次递增让同时在途的旧查询失效，避免覆盖新二维码。
  const pairEpoch = useRef(0);
  const [busy, setBusy] = useState(false);
  const [replacement, setReplacement] = useState<{ id: string; name: string } | null>(null);

  useEffect(() => {
    let disposed = false;
    if (online) {
      void client
        .phoneSettings()
        .then((value) => {
          if (disposed) return;
          setPreview(null);
          setSettings(value);
          setAddress(value.address || value.addresses?.[0] || "");
          setPort(String(value.port ?? 8766));
        })
        .catch((reason: unknown) => {
          if (!disposed) setError(reason instanceof Error ? reason.message : "手机设置读取失败。");
        });
    }
    return () => {
      disposed = true;
    };
  }, [client, online]);

  useEffect(() => {
    let disposed = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    setPairing(null);
    async function read(): Promise<void> {
      if (!online || target === undefined) return;
      const epoch = pairEpoch.current;
      try {
        const value = await client.phonePairing(target);
        if (!disposed && epoch === pairEpoch.current) {
          setPairing(value);
          setPairError("");
        }
      } catch (reason: unknown) {
        if (!disposed && epoch === pairEpoch.current) {
          setPairing(null);
          setPairError(reason instanceof Error ? reason.message : "配对状态读取失败。");
        }
      } finally {
        if (!disposed) {
          timer = setTimeout(() => {
            void read();
          }, 1000);
        }
      }
    }
    void read();
    return () => {
      disposed = true;
      clearTimeout(timer);
    };
  }, [client, online, target]);

  async function operate(operation: "open" | "replace" | "preview" | "save"): Promise<void> {
    setBusy(true);
    setError("");
    setNotice("");
    if (operation === "open" || operation === "replace") pairEpoch.current++;
    try {
      if (operation === "open" && target !== undefined) {
        setPairing(await client.phonePairing(target, true));
      } else if (operation === "replace" && target !== undefined && replacement !== null) {
        const result = await client.replacePhonePairing(target, replacement.id);
        if (result.status !== "ready") throw new Error("尚未取得新配对二维码，请重新读取 Engine 状态。");
        setPairing(result);
        setReplacement(null);
        setNotice("旧配对已撤销，请用新安装的 App 扫描二维码。Engine 中的历史记录保留。");
      } else if (operation === "preview") {
        setPreview(null);
        const result = await client.phoneConfigure({ action: "preview", address, port: Number(port) });
        if (
          typeof result.preview_id !== "string" ||
          typeof result.url !== "string" ||
          typeof result.create_identity !== "boolean"
        ) {
          throw new Error("没有取得有效预览，请重试。");
        }
        setPreview({ id: result.preview_id, url: result.url, create: result.create_identity });
      } else if (operation === "save" && preview !== null) {
        const result = await client.phoneConfigure({ action: "save", preview_id: preview.id });
        if (result.saved !== true || result.restart_required !== true) {
          throw new Error("尚未确认保存，请重新读取设置。");
        }
        setPreview(null);
        setNotice("手机设置已保存，原配置已备份。请正常关闭并重新打开 Engine，再回到这里显示配对二维码。");
      }
    } catch (reason: unknown) {
      setError(reason instanceof Error ? reason.message : "操作未完成，请重试。");
    } finally {
      if (operation === "open" || operation === "replace") pairEpoch.current++;
      setBusy(false);
    }
  }

  // 即使下一次状态请求迟迟没有返回，也不能继续展示过期的邀请。
  useEffect(() => {
    if (pairing?.status !== "ready" || !pairing.expires_at) return;
    const timer = setTimeout(() => setPairing({ status: "expired" }), Math.max(0, pairing.expires_at * 1000 - Date.now()));
    return () => clearTimeout(timer);
  }, [pairing]);

  const ready = online && pairing?.status === "ready" && (pairing.expires_at ?? 0) * 1000 > Date.now();
  const blocked = !online || busy;
  return (
    <article className="phone-connection">
      <div className="studio-head">
        <h2 className="studio-title">Purrcept Go 手机配对</h2>
        <div className="sense-btn-row">
          {online && target !== undefined && (
            pairing?.status === "paired" ? (
              <button className="ed-btn" disabled={busy} onClick={() => {
                if (!pairing.device_id) return;
                setError("");
                setReplacement({ id: pairing.device_id, name: pairing.name ?? "安卓手机" });
              }}>重新配对</button>
            ) : (
              <button className="ed-btn primary" disabled={busy} onClick={() => void operate("open")}>
                {ready ? "刷新配对二维码" : "显示配对二维码"}
              </button>
            )
          )}
          <button className="ed-btn" disabled={busy} onClick={() => setEditing(!editing)}>
            {editing ? "收起手机设置" : "设置手机连接"}
          </button>
        </div>
      </div>

      {!online ? (
        <p role="status">连接中断，配对二维码已收起。连接恢复后会重新读取。</p>
      ) : target === undefined ? (
        <p>尚未启用手机插件。保存设置并重启 Engine 后即可配对。</p>
      ) : pairing?.status === "paired" ? (
        <p role="status">已绑定设备：{pairing.name ?? "安卓手机"}</p>
      ) : ready && pairing ? (
        <div className="qr-preview-box">
          <svg viewBox={`0 0 ${pairing.qr_size} ${pairing.qr_size}`} role="img"
            aria-label="手机配对二维码" shapeRendering="crispEdges" width="220" height="220">
            <rect width="100%" height="100%" fill="white" />
            <path d={pairing.qr_path} fill="black" />
          </svg>
          <div>
            <p>在同一局域网内用 Purrcept Go 扫码，请勿分享二维码。</p>
            <p>{pairing.url} · 有效至 {new Date((pairing.expires_at ?? 0) * 1000).toLocaleTimeString("zh-CN")}</p>
            <details><summary>核对电脑证书</summary>{pairing.certificate_sha256?.toUpperCase()}</details>
          </div>
        </div>
      ) : (
        <p className="studio-note">{pairing?.status === "unavailable"
          ? "手机监听器尚未就绪，请查看启动日志。"
          : "让手机和电脑连接同一个 Wi-Fi，显示二维码后两分钟内扫码。"}</p>
      )}

      {editing && (settings?.available ? (
        <>
          <p className="studio-note">保存到 {settings.config_name}，下次启动后生效。</p>
          <div className="voice-fields">
            <label>手机可访问的电脑地址
              <input className="s-input" list="phone-addresses" value={address} disabled={blocked}
                onChange={(event) => { setAddress(event.target.value); setPreview(null); }} />
            </label>
            <label>连接端口
              <input className="s-input" type="number" min="1" max="65535" value={port} disabled={blocked}
                onChange={(event) => { setPort(event.target.value); setPreview(null); }} />
            </label>
          </div>
          <datalist id="phone-addresses">
            {settings.addresses?.map((item) => <option key={item} value={item} />)}
          </datalist>
          {preview ? (
            <>
              <p>启用 {preview.url}，{preview.create ? "创建本机 TLS 证书" : "保留已有证书身份"}，自动备份原配置。</p>
              <button className="ed-btn primary" disabled={blocked} onClick={() => void operate("save")}>保存手机设置</button>
            </>
          ) : (
            <button className="ed-btn" disabled={blocked} onClick={() => void operate("preview")}>查看将要保存的改动</button>
          )}
        </>
      ) : <p>{settings?.message ?? "正在读取当前配置…"}</p>)}
      {notice && <p role="status">{notice}</p>}
      {(error || pairError) && !replacement && <p role="alert">{error || pairError}</p>}

      {replacement && (
        <dialog className="cmd-dialog" aria-labelledby="replace-title"
          ref={(node) => { if (node && !node.open) node.showModal(); }}
          onCancel={(event) => { event.preventDefault(); if (!busy) setReplacement(null); }}>
          <h3 id="replace-title">重新配对手机？</h3>
          <p>将撤销「{replacement.name}」的连接凭据并断开连接，保留历史记录。请用新安装的 App 扫码。</p>
          {error && <p role="alert">{error}</p>}
          <div className="sense-btn-row">
            <button className="ed-btn" disabled={busy} onClick={() => setReplacement(null)}>取消</button>
            <button className="ed-btn primary" disabled={blocked} onClick={() => void operate("replace")}>撤销旧配对并显示二维码</button>
          </div>
        </dialog>
      )}
    </article>
  );
}
