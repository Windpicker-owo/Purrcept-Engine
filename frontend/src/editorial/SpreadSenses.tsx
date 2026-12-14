import { useCallback, useEffect, useMemo, useRef, useState, type ReactElement } from "react";
    import type { PanelClient, PanelState } from "../client";
    import type { Device } from "../contracts";
    import type { Live2DPreferencesData, Live2DPreferencesView, StudioStatus, VoiceProfileData } from "../model/admin";
    import { deviceSummary } from "../model/devices";
    import { deviceName } from "../model/names";
    import type { PhonePairing, PhoneSetup } from "../model/phone";

    interface OrbitItem {
      readonly id: string;
      readonly name: string;
      readonly status: string;
      readonly online: boolean;
      readonly meta: string;
      readonly note: string;
      readonly kind: "device" | "voice-studio" | "live2d-studio" | "phone";
      readonly device?: Device;
    }

    const LEFT_YAW = -0.58;
    const RIGHT_YAW = 0.58;
    const ROW_PITCHES = [-0.2, 0.0, 0.22] as const;

    export function SpreadSenses({
      client,
      state,
      active,
      initialSelected,
      onTourGuide,
      onSenseStatsChange,
    }: {
      client: PanelClient;
      state: PanelState;
      active: boolean;
      initialSelected: string | null;
      onTourGuide: (yaw: number, pitch: number, caption: string) => void;
      onSenseStatsChange?: (label: string) => void;
    }): ReactElement {
      const [selectedId, setSelectedId] = useState<string>(initialSelected ?? "");
      const [hubCaption, setHubCaption] = useState("悬停卡片我转头带你参观 · 点击展开下方控制台");

      const [studioStatus, setStudioStatus] = useState<StudioStatus | null>(null);
      const [voiceProfile, setVoiceProfile] = useState<VoiceProfileData | null>(null);
      const [voiceRev, setVoiceRev] = useState("");
      const [voiceMsg, setVoiceMsg] = useState<string | null>(null);
      const [voiceBusy, setVoiceBusy] = useState(false);
      const [previewAudioUrl, setPreviewAudioUrl] = useState<string | null>(null);

      const [l2dView, setL2dView] = useState<Live2DPreferencesView | null>(null);
      const [l2dDraft, setL2dDraft] = useState<Live2DPreferencesData | null>(null);
      const [l2dMsg, setL2dMsg] = useState<string | null>(null);
      const [l2dBusy, setL2dBusy] = useState(false);

      const [phoneSetup, setPhoneSetup] = useState<PhoneSetup | null>(null);
      const [phonePairing, setPhonePairing] = useState<PhonePairing | null>(null);
      const [phoneMsg, setPhoneMsg] = useState<string | null>(null);
      const [phoneBusy, setPhoneBusy] = useState(false);

      const [ctrlMsg, setCtrlMsg] = useState<string | null>(null);
      const [ctrlBusy, setCtrlBusy] = useState(false);
      const [previewUrl, setPreviewUrl] = useState<string | null>(null);
      const previewBlobRef = useRef<string | null>(null);

      const devices = state.snapshot?.devices ?? [];
      const phoneDevice = useMemo(() => devices.find((d) => d.kind === "phone"), [devices]);

      const orbitItems = useMemo<readonly OrbitItem[]>(() => {
        const items: OrbitItem[] = [];
        for (const dev of devices) {
          const sum = deviceSummary(dev);
          const st = String(dev.state.state ?? "");
          const online = ["online", "ready", "connected", "running", "listening", "paired", "open"].includes(st);
          items.push({
            id: dev.instance_id,
            name: deviceName(dev),
            status: st || (online ? "在线" : "未连接"),
            online,
            meta: `${dev.kind ?? "device"} · ${dev.instance_id}`,
            note: sum.join(" · ") || `${deviceName(dev)}状态同步中`,
            kind: dev.kind === "phone" ? "phone" : "device",
            device: dev,
          });
        }
        items.push({
          id: "studio",
          name: "声线调音室",
          status: studioStatus ? (voiceProfile?.enabled ? "已启用" : "待调音") : "内嵌调音",
          online: Boolean(voiceProfile?.enabled),
          meta: studioStatus ? `${studioStatus.voice.profile_name} · ${studioStatus.voice.sample_rate}Hz` : "实时变调与三段均衡",
          note: "调整音高、高通滤波、三段均衡与压限，试听并写回宿主声线配置。",
          kind: "voice-studio",
        });
        items.push({
          id: "live2d",
          name: "Live2D 表演",
          status: l2dView?.available ? "可调节" : "待连接",
          online: Boolean(l2dView?.available),
          meta: l2dView?.available ? l2dView.model_id || "VTube Studio" : "桌面神态与口型曲线",
          note: "微调待机视线、头身幅度与口型跟随曲线，实时同步到 VTube Studio。",
          kind: "live2d-studio",
        });
        if (!phoneDevice) {
          items.push({
            id: "phone",
            name: "手机配对",
            status: phoneSetup?.available ? "可配对" : "未启用",
            online: phonePairing?.status === "paired",
            meta: phoneSetup?.available ? `${phoneSetup.address}:${phoneSetup.port}` : "Purrcept Go 局域网桥",
            note: "局域网扫码连接安卓手机，随时发消息与查状态。",
            kind: "phone",
          });
        }
        return items;
      }, [devices, l2dView, phoneDevice, phonePairing?.status, phoneSetup, studioStatus, voiceProfile?.enabled]);

      useEffect(() => {
        const onlineCount = orbitItems.filter((i) => i.online).length;
        onSenseStatsChange?.(`${onlineCount}/${orbitItems.length} 感官在线`);
      }, [onSenseStatsChange, orbitItems]);

      useEffect(() => {
        if (initialSelected) {
          setSelectedId(initialSelected);
        } else if (!selectedId && orbitItems[0]) {
          setSelectedId(orbitItems[0].id);
        }
      }, [initialSelected, orbitItems, selectedId]);

      const current = useMemo(
        () => orbitItems.find((i) => i.id === selectedId) ?? orbitItems[0] ?? null,
        [orbitItems, selectedId],
      );

      const leftItems = useMemo(() => orbitItems.filter((_, i) => i % 2 === 0), [orbitItems]);
      const rightItems = useMemo(() => orbitItems.filter((_, i) => i % 2 === 1), [orbitItems]);

      const loadAux = useCallback(async (): Promise<void> => {
        try {
          const [st, prof] = await Promise.all([client.studioStatus(), client.loadVoiceProfile()]);
          setStudioStatus(st);
          setVoiceProfile(prof.profile);
          setVoiceRev(prof.revision);
        } catch {
          // optional studio backend
        }
        try {
          const lv = await client.loadLive2DPreferences();
          setL2dView(lv);
          if (lv.available) setL2dDraft(lv.preferences);
        } catch {
          // optional live2d
        }
        try {
          const ps = await client.phoneSettings();
          setPhoneSetup(ps);
        } catch {
          // optional phone
        }
      }, [client]);

      useEffect(() => {
        if (active) void loadAux();
      }, [active, loadAux]);

      useEffect(() => {
        if (!active || !current?.device?.has_preview || !state.online) {
          setPreviewUrl(null);
          return;
        }
        let cancelled = false;
        const fetchPreview = async (): Promise<void> => {
          try {
            const res = await fetch(client.apiPath(`/api/preview/${encodeURIComponent(current.device!.instance_id)}`), {
              cache: "no-store",
            });
            if (!res.ok || res.status === 204 || cancelled) return;
            const blob = await res.blob();
            if (cancelled) return;
            const url = URL.createObjectURL(blob);
            if (previewBlobRef.current) URL.revokeObjectURL(previewBlobRef.current);
            previewBlobRef.current = url;
            setPreviewUrl(url);
          } catch {
            // ignore transient preview failures
          }
        };
        void fetchPreview();
        return () => {
          cancelled = true;
        };
      }, [active, client, current?.device, state.online]);

      useEffect(() => {
        return () => {
          if (previewBlobRef.current) URL.revokeObjectURL(previewBlobRef.current);
          if (previewAudioUrl) URL.revokeObjectURL(previewAudioUrl);
        };
      }, [previewAudioUrl]);

      const handleControl = async (dev: Device, opKey: string, title: string): Promise<void> => {
        if (!state.online || !state.snapshot) {
          setCtrlMsg("当前未连接本机服务，无法发送控制。");
          return;
        }
        setCtrlBusy(true);
        setCtrlMsg(null);
        try {
          await client.submit(dev.instance_id, opKey, dev.revision ?? "0", {}, title);
          setCtrlMsg(`已提交「${title}」，正在同步设备状态…`);
        } catch (err) {
          setCtrlMsg(err instanceof Error ? err.message : String(err));
        } finally {
          setCtrlBusy(false);
        }
      };

      const handleSaveVoice = async (): Promise<void> => {
        if (!voiceProfile) return;
        setVoiceBusy(true);
        setVoiceMsg(null);
        try {
          const saved = await client.saveVoiceProfile(voiceRev, voiceProfile);
          setVoiceProfile(saved.profile);
          setVoiceRev(saved.revision);
          setVoiceMsg("声线配置已保存并生效。");
        } catch (err) {
          setVoiceMsg(err instanceof Error ? err.message : String(err));
        } finally {
          setVoiceBusy(false);
        }
      };

      const handleRenderVoice = async (): Promise<void> => {
        if (!voiceProfile || !studioStatus?.voice.clip_id) {
          setVoiceMsg("当前尚未上传试听干声片段。");
          return;
        }
        setVoiceBusy(true);
        setVoiceMsg(null);
        try {
          const blob = await client.renderVoicePreviewBlob(studioStatus.voice.clip_id, voiceProfile);
          if (previewAudioUrl) URL.revokeObjectURL(previewAudioUrl);
          setPreviewAudioUrl(URL.createObjectURL(blob));
          setVoiceMsg("试听渲染完成。");
        } catch (err) {
          setVoiceMsg(err instanceof Error ? err.message : String(err));
        } finally {
          setVoiceBusy(false);
        }
      };

      const handleSaveLive2D = async (): Promise<void> => {
        if (!l2dDraft || !l2dView?.available) return;
        setL2dBusy(true);
        setL2dMsg(null);
        try {
          const saved = await client.saveLive2DPreferences(l2dView.revision, l2dDraft);
          setL2dView(saved);
          if (saved.available) setL2dDraft(saved.preferences);
          setL2dMsg("Live2D 表演参数已保存。");
        } catch (err) {
          setL2dMsg(err instanceof Error ? err.message : String(err));
        } finally {
          setL2dBusy(false);
        }
      };

      const handleLoadPairing = async (renew = false): Promise<void> => {
        const target = phoneDevice?.instance_id ?? "phone";
        setPhoneBusy(true);
        setPhoneMsg(null);
        try {
          const res = await client.phonePairing(target, renew);
          setPhonePairing(res);
          setPhoneMsg(renew ? "已刷新配对二维码。" : null);
        } catch (err) {
          setPhoneMsg(err instanceof Error ? err.message : String(err));
        } finally {
          setPhoneBusy(false);
        }
      };

      const renderCard = (item: OrbitItem, side: "left" | "right", rowIdx: number): ReactElement => {
        const yaw = side === "left" ? LEFT_YAW : RIGHT_YAW;
        const pitch = ROW_PITCHES[Math.min(rowIdx, ROW_PITCHES.length - 1)] ?? 0;
        const isSelected = current?.id === item.id;
        return (
          <button
            key={item.id}
            type="button"
            className={`sense-card ${item.online ? "online" : ""} ${isSelected ? "selected" : ""}`}
            onMouseEnter={() => {
              const cap = `${item.name} · ${item.status}`;
              setHubCaption(cap);
              onTourGuide(yaw, pitch, cap);
            }}
            onClick={() => {
              setSelectedId(item.id);
              setCtrlMsg(null);
              const cap = `已展开 ${item.name} 控制台`;
              setHubCaption(cap);
              onTourGuide(yaw, pitch, cap);
            }}
          >
            <div className="s-top">
              <span className="s-name">{item.name}</span>
              <span className={`s-state ${item.online ? "on" : ""}`}>
                <i />
                {item.status}
              </span>
            </div>
            <div className="s-meta mono">{item.meta}</div>
          </button>
        );
      };

      return (
        <section className="spread poster-senses" data-index="3" aria-label="感官与身体">
          <div className="poster-bg-num center-side" aria-hidden="true">04</div>
          <div className="spread-frame dense-spread spread-senses-dense">
            <div className="senses-orbit-stage poster-orbit dense-orbit">
              <div className="senses-col senses-col-left">
                {leftItems.map((it, idx) => renderCard(it, "left", idx))}
              </div>

              <div className="senses-hub poster-hub">
                <div className="hub-ring lg" aria-hidden="true" />
                <div className="cat-anchor" id="slotCat3" style={{ width: 204, height: 204 }} />
                <h2 className="poster-word hub-word">感官</h2>
                <div className="hub-caption mono">{hubCaption}</div>
              </div>

              <div className="senses-col senses-col-right">
                {rightItems.map((it, idx) => renderCard(it, "right", idx))}
              </div>
            </div>

            <div className="sense-studio-panel dense-console" data-inner-scroll="true">
              {!current ? (
                <div className="empty-whisper">当前没有检测到启用的感官或设备插件。</div>
              ) : current.kind === "voice-studio" ? (
                <div>
                  <div className="studio-head">
                    <div>
                      <div className="studio-title">声线调音室 · {studioStatus?.voice.profile_name || "默认配置"}</div>
                      <div className="studio-sub mono">
                        {studioStatus ? `${studioStatus.voice.sample_rate}Hz · ${studioStatus.voice.clip_id ? "已有干声样本" : "未上传干声"}` : "连接到运行中宿主后加载声线曲线"}
                      </div>
                    </div>
                    <div className="sense-btn-row" style={{ marginTop: 0 }}>
                      {voiceProfile ? (
                        <>
                          <button
                            type="button"
                            className="ed-btn"
                            disabled={voiceBusy}
                            onClick={() => setVoiceProfile({ ...voiceProfile, enabled: !voiceProfile.enabled })}
                          >
                            {voiceProfile.enabled ? "已开启效果链" : "已旁通"}
                          </button>
                          <button type="button" className="ed-btn" disabled={voiceBusy} onClick={() => void handleRenderVoice()}>
                            试听渲染
                          </button>
                          <button type="button" className="ed-btn primary" disabled={voiceBusy} onClick={() => void handleSaveVoice()}>
                            {voiceBusy ? "保存中…" : "保存声线"}
                          </button>
                        </>
                      ) : (
                        <button type="button" className="ed-btn" onClick={() => void loadAux()}>重新读取</button>
                      )}
                    </div>
                  </div>
                  {voiceMsg ? <div className="inline-ok" style={{ marginTop: 8 }}>{voiceMsg}</div> : null}
                  {voiceProfile ? (
                    <div className="studio-sliders-grid">
                      {([
                        ["音高 (半音)", "pitch_semitones", -6, 6, 0.1, "st"],
                        ["高通截止", "highpass_hz", 20, 300, 5, "Hz"],
                        ["低频增益", "low_db", -12, 12, 0.5, "dB"],
                        ["中频增益", "mid_db", -12, 12, 0.5, "dB"],
                        ["高频增益", "high_db", -12, 12, 0.5, "dB"],
                        ["总输出增益", "gain_db", -12, 12, 0.5, "dB"],
                      ] as const).map(([label, key, min, max, step, unit]) => (
                        <div key={key} className="studio-slider-cell">
                          <label>
                            <span>{label}</span>
                            <strong>{voiceProfile[key].toFixed(step < 1 ? 1 : 0)}{unit}</strong>
                          </label>
                          <input
                            type="range"
                            min={min}
                            max={max}
                            step={step}
                            value={voiceProfile[key]}
                            onChange={(e) => setVoiceProfile({ ...voiceProfile, [key]: Number(e.target.value) })}
                          />
                        </div>
                      ))}
                    </div>
                  ) : (
                    <p className="studio-note" style={{ marginTop: 8 }}>当前宿主未开启声线调音室服务或尚未返回配置。</p>
                  )}
                  {previewAudioUrl ? <audio controls src={previewAudioUrl} style={{ width: "100%", marginTop: 10, height: 34 }} /> : null}
                </div>
              ) : current.kind === "live2d-studio" ? (
                <div>
                  <div className="studio-head">
                    <div>
                      <div className="studio-title">Live2D 身体表演 · {l2dView?.available ? l2dView.model_id || "VTS 模型" : "未连接"}</div>
                      <div className="studio-sub mono">{l2dView?.available ? `revision ${l2dView.revision.slice(0, 8)}` : l2dView?.message || "启动 VTube Studio 后可调节参数"}</div>
                    </div>
                    {l2dDraft && l2dView?.available ? (
                      <button type="button" className="ed-btn primary" disabled={l2dBusy} onClick={() => void handleSaveLive2D()}>
                        {l2dBusy ? "保存中…" : "保存 Live2D 参数"}
                      </button>
                    ) : (
                      <button type="button" className="ed-btn" onClick={() => void loadAux()}>重新读取</button>
                    )}
                  </div>
                  {l2dMsg ? <div className="inline-ok" style={{ marginTop: 8 }}>{l2dMsg}</div> : null}
                  {l2dDraft ? (
                    <div className="studio-sliders-grid">
                      {([
                        ["头部 X 缩放", "head_x", 0, 2, 0.05],
                        ["头部 Y 缩放", "head_y", 0, 2, 0.05],
                        ["待机视线幅度", "idle_gaze_scale", 0, 2, 0.05],
                        ["待机姿态幅度", "idle_posture_scale", 0, 2, 0.05],
                        ["口型增益", "mouth_gain", 0.2, 3, 0.05],
                        ["口型张合 Gamma", "mouth_gamma", 0.3, 2.5, 0.05],
                      ] as const).map(([label, key, min, max, step]) => (
                        <div key={key} className="studio-slider-cell">
                          <label>
                            <span>{label}</span>
                            <strong>{l2dDraft[key].toFixed(2)}</strong>
                          </label>
                          <input
                            type="range"
                            min={min}
                            max={max}
                            step={step}
                            value={l2dDraft[key]}
                            onChange={(e) => setL2dDraft({ ...l2dDraft, [key]: Number(e.target.value) })}
                          />
                        </div>
                      ))}
                    </div>
                  ) : (
                    <p className="studio-note" style={{ marginTop: 8 }}>{l2dView && !l2dView.available ? l2dView.message : "Live2D 偏好未就绪。"}</p>
                  )}
                </div>
              ) : current.kind === "phone" ? (
                <div>
                  <div className="studio-head">
                    <div>
                      <div className="studio-title">Purrcept Go 手机配对</div>
                      <div className="studio-sub mono">
                        {phoneSetup?.available ? `${phoneSetup.address}:${phoneSetup.port}` : phoneSetup?.message || "未开启手机通道插件"}
                      </div>
                    </div>
                    <div className="sense-btn-row" style={{ marginTop: 0 }}>
                      <button type="button" className="ed-btn" disabled={phoneBusy} onClick={() => void handleLoadPairing(false)}>
                        读取配对状态
                      </button>
                      <button type="button" className="ed-btn primary" disabled={phoneBusy || !state.online} onClick={() => void handleLoadPairing(true)}>
                        生成新配对码
                      </button>
                    </div>
                  </div>
                  {phoneMsg ? <div className="inline-ok" style={{ marginTop: 8 }}>{phoneMsg}</div> : null}
                  {phonePairing ? (
                    <div className="qr-preview-box" style={{ marginTop: 10 }}>
                      {phonePairing.status === "ready" && phonePairing.qr_path && phonePairing.qr_size ? (
                        <svg
                          viewBox={`0 0 ${phonePairing.qr_size} ${phonePairing.qr_size}`}
                          width={132}
                          height={132}
                          style={{ background: "#fff", borderRadius: 12, padding: 6, border: "1px solid var(--line)" }}
                          aria-label="手机配对二维码"
                        >
                          <path d={phonePairing.qr_path} fill="#111" />
                        </svg>
                      ) : null}
                      <div>
                        <div className="studio-note">当前状态：<strong>{phonePairing.status}</strong>{phonePairing.name ? ` · ${phonePairing.name}` : ""}</div>
                        {phonePairing.url ? <div className="studio-sub mono" style={{ marginTop: 4 }}>{phonePairing.url}</div> : null}
                      </div>
                    </div>
                  ) : (
                    <p className="studio-note" style={{ marginTop: 8 }}>{current.note}</p>
                  )}
                </div>
              ) : (
                <div>
                  <div className="studio-head">
                    <div>
                      <div className="studio-title">{current.name} · {current.status}</div>
                      <div className="studio-sub mono">{current.meta}</div>
                    </div>
                    <div className="sense-btn-row" style={{ marginTop: 0 }}>
                      {(current.device?.controls ?? []).map((ctrl) => (
                        <button
                          key={ctrl.key}
                          type="button"
                          className="ed-btn"
                          disabled={ctrlBusy || !state.online}
                          onClick={() => void handleControl(current.device!, ctrl.key, ctrl.title)}
                        >
                          {ctrl.title}
                        </button>
                      ))}
                      <button type="button" className="ed-btn" onClick={() => void client.refresh()}>刷新状态</button>
                    </div>
                  </div>
                  <p className="studio-note" style={{ marginTop: 8 }}>{current.note}</p>
                  {ctrlMsg ? <div className="inline-ok" style={{ marginTop: 8 }}>{ctrlMsg}</div> : null}
                  {current.device ? (
                    <div className="studio-facts">
                      {Object.entries(current.device.state).slice(0, 6).map(([k, v]) => (
                        <div key={k} className="studio-fact">
                          <span>{k}</span>
                          <strong className="mono">{typeof v === "object" ? JSON.stringify(v) : String(v)}</strong>
                        </div>
                      ))}
                    </div>
                  ) : null}
                  {previewUrl ? <img className="preview-frame-img" src={previewUrl} alt={`${current.name} 最新画面预览`} /> : null}
                </div>
              )}
            </div>
          </div>
        </section>
      );
    }
    