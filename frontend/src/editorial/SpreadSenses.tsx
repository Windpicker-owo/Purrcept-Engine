/** 从设备快照构造感官列表，选中的设备或工作室独立维护自己的参数与预览。 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactElement } from "react";
    import type { HostPose } from "../cat3d/engine";
    import type { PanelClient, PanelState } from "../client";
    import type { Device, ObjectValue } from "../contracts";
    import type { Live2DPreferencesData, Live2DPreferencesView, StudioStatus, VoiceProfileData } from "../model/admin";
    import { submitAndCheck, targetReason } from "../model/controls";
    import { computerReason, deviceSummary } from "../model/devices";
    import { deviceMark } from "../semantics";
    import { deviceName } from "../model/names";
    import type { PhonePairing, PhoneSetup } from "../model/phone";

    import { PanelIcon, type PanelIconName } from "./PanelIcon";

    const deviceIcons: Readonly<Record<string, PanelIconName>> = {
      qq: "chat",
      voice_input: "mic",
      audio: "senses",
      microphone: "senses",
      computer: "computer",
      phone: "phone",
      live2d: "face",
      "voice-studio": "sliders",
      "live2d-studio": "face",
      notebook: "memory",
      image: "image",
      audio_file: "senses",
      video_file: "video",
      stickers: "spark",
      console: "terminal",
      clock: "clock",
      browser: "globe",
      bed: "moon",
      live_stage: "sliders",
      meme: "spark",
      maicraft: "live",
      bilibili: "video",
      gpt_image: "image",
      codex: "code",
      subagent: "trace",
    };

    const DEVICE_PRIORITY: Readonly<Record<string, number>> = {
      qq: 1, computer: 2, phone: 3, audio: 4, voice_input: 5, live2d: 6,
      "voice-studio": 7, "live2d-studio": 8,
      browser: 12, notebook: 13, codex: 14, bilibili: 15, gpt_image: 16,
      clock: 17, console: 18, bed: 19, maicraft: 20, meme: 21, subagent: 22,
      image: 30, audio_file: 31, video_file: 32, stickers: 33, live_stage: 34,
    };

    function itemOrder(item: OrbitItem): number {
      const byKind = item.device?.kind ? DEVICE_PRIORITY[item.device.kind] : undefined;
      const byId = DEVICE_PRIORITY[item.id] ?? DEVICE_PRIORITY[item.kind];
      return byKind ?? byId ?? 50;
    }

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

    /** 从设备快照构造感官列表。 */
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
      onTourGuide: (pose: HostPose | null) => void;
      onSenseStatsChange?: (label: string) => void;
    }): ReactElement {
      const [selectedId, setSelectedId] = useState<string>(initialSelected ?? "");
      const [hovered, setHovered] = useState<string | null>(null);
      const [focused, setFocused] = useState<string | null>(null);
      const hub = useRef<HTMLDivElement>(null);
      const cardNodes = useRef(new Map<string, HTMLButtonElement>());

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

      const [microphone, setMicrophone] = useState("");
      const [inputMode, setInputMode] = useState("");
      const [ctrlMsg, setCtrlMsg] = useState<{ device: string; text: string } | null>(null);
      const [ctrlBusy, setCtrlBusy] = useState(false);
      const [preview, setPreview] = useState<{ id: string; url: string } | null>(null);
      const previewBlobRef = useRef<string | null>(null);

      const devices = state.snapshot?.devices ?? [];
      const phoneDevice = useMemo(() => devices.find((d) => d.kind === "phone"), [devices]);

      const orbitItems = useMemo<readonly OrbitItem[]>(() => {
        if (!state.snapshot && state.online) return [];
        const items: OrbitItem[] = [];
        for (const dev of devices) {
          const sum = deviceSummary(dev);
          const status = deviceMark(dev);
          const online = ["completed", "acting", "perceiving"].includes(status.state);
          items.push({
            id: dev.instance_id,
            name: deviceName(dev),
            status: status.label,
            online,
            meta: dev.kind && dev.kind !== dev.instance_id ? `${dev.kind} · ${dev.instance_id}` : dev.instance_id,
            note: sum.join(" · ") || `${deviceName(dev)}状态同步中`,
            kind: dev.kind === "phone" ? "phone" : "device",
            device: dev,
          });
        }
        items.push({
          id: "studio:voice",
          name: "声线调音室",
          status: studioStatus ? (voiceProfile?.enabled ? "已启用" : "已旁通") : "未连接",
          online: Boolean(voiceProfile?.enabled),
          meta: studioStatus ? `${studioStatus.voice.profile_name} · ${studioStatus.voice.sample_rate}Hz` : "实时变调与三段均衡",
          note: "调整音高、高通滤波、三段均衡与压限，试听并写回宿主声线配置。",
          kind: "voice-studio",
        });
        items.push({
          id: "studio:live2d",
          name: "Live2D 表演",
          status: l2dView?.available ? "可调节" : "待连接",
          online: Boolean(l2dView?.available),
          meta: l2dView?.available ? l2dView.model_id || "VTube Studio" : "桌面神态与口型曲线",
          note: "微调待机视线、头身幅度与口型跟随曲线，实时同步到 VTube Studio。",
          kind: "live2d-studio",
        });
        if (state.snapshot && !phoneDevice) {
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
        return items.sort((a, b) => itemOrder(a) - itemOrder(b));
      }, [devices, l2dView, phoneDevice, phonePairing?.status, phoneSetup, state.online, state.snapshot, studioStatus, voiceProfile?.enabled]);

      const connected = orbitItems.filter((item) => item.device && item.online).length;
      const deviceStats = devices.length ? `${connected}/${devices.length} 设备在线` : "感官设备";
      useEffect(() => { onSenseStatsChange?.(deviceStats); }, [deviceStats, onSenseStatsChange]);

      useEffect(() => {
        if (initialSelected) setSelectedId(initialSelected);
      }, [initialSelected]);

      const current = useMemo(
        () => orbitItems.find((i) => i.id === selectedId) ?? orbitItems[0] ?? null,
        [orbitItems, selectedId],
      );

      // 按身份读取最新快照，设备在鼠标静止时上线或断开也要更新眼型和耳位。
      const inspecting = orbitItems.find((item) => item.id === (hovered ?? focused));
      const guide = inspecting ?? current;
      const guideId = guide?.id;
      const guideOnline = guide?.online;
      const guideStatus = guide?.device?.state.state;
      const failed = !!guide?.device?.state.error || guideStatus === "failed" || guideStatus === "exhausted";

      useLayoutEffect(() => {
        if (!active || !guideId) return;
        const anchor = hub.current;
        const card = cardNodes.current.get(guideId);
        if (!anchor || !card) return;

        const look = (): void => {
          // 横排与手机竖排的卡片方向不同，直接以页面中的卡片中心为视线落点。
          const rect = card.getBoundingClientRect();
          const head = anchor.getBoundingClientRect();
          const dx = rect.left + rect.width / 2 - head.left - head.width / 2;
          const dy = rect.top + rect.height / 2 - head.top - head.height / 2;
          const side = Math.sign(dx);
          const yaw = Math.tanh(dx / 230) * 0.44;
          const pitch = Math.tanh(dy / 135) * 0.24;
          const pose: HostPose = {
            yaw, pitch, roll: side * 0.08, gazeX: yaw * 0.78, gazeY: pitch,
            eyeKey: "curious", pointerScale: 0.09, earL: side < 0 ? 1 : 0.35, earR: side > 0 ? 1 : 0.35,
          };
          if (failed) {
            Object.assign(pose, { eyeKey: "inspect", earBack: 0.7, earSplay: 0.55, roll: -side * 0.13 });
          } else if (!guideOnline) {
            Object.assign(pose, { eyeKey: "pensive", earBack: 0.35, earL: -0.2, earR: -0.35, roll: side * 0.2 });
          } else if (guideStatus === "listening" || guideStatus === "running") {
            Object.assign(pose, { eyeKey: "focused", earL: 1.3, earR: 1.3, roll: 0 });
          }
          onTourGuide(pose);
        };
        look();
        const observer = new ResizeObserver(look);
        observer.observe(anchor);
        observer.observe(card);
        const column = card.parentElement;
        column?.addEventListener("scroll", look, { passive: true });
        window.addEventListener("resize", look);
        return () => {
          observer.disconnect();
          column?.removeEventListener("scroll", look);
          window.removeEventListener("resize", look);
          onTourGuide(null);
        };
      }, [active, failed, guideId, guideOnline, guideStatus, onTourGuide, orbitItems.length]);

      useEffect(() => {
        if (!active) {
          setHovered(null);
          setFocused(null);
        }
      }, [active]);

      const device = current?.device;
      const voice = device?.kind === "voice_input" ? device.state : undefined;
      const microphones = Array.isArray(voice?.devices) ? voice.devices.flatMap((item) => {
        if (item && typeof item === "object" && !Array.isArray(item) &&
            typeof item.index === "number" && typeof item.name === "string") {
          return [{ index: item.index, name: item.name }];
        }
        return [];
      }) : [];
      const modes = Array.isArray(voice?.available_modes)
        ? voice.available_modes.filter((mode) => mode === "asr" || mode === "audio") : [];

      useEffect(() => {
        setMicrophone("");
        setInputMode("");
        setCtrlMsg(null);
      }, [device?.instance_id]);

      const leftItems = useMemo(() => orbitItems.filter((_, i) => i % 2 === 0), [orbitItems]);
      const rightItems = useMemo(() => orbitItems.filter((_, i) => i % 2 === 1), [orbitItems]);

      const loadAux = useCallback(async (): Promise<void> => {
        try {
          const [st, prof] = await Promise.all([client.studioStatus(), client.loadVoiceProfile()]);
          setStudioStatus(st);
          setVoiceProfile(prof.profile);
          setVoiceRev(prof.revision);
        } catch {
          // 调音室与其他插件独立启用，缺失时保留本页其余控制。
        }
        try {
          const lv = await client.loadLive2DPreferences();
          setL2dView(lv);
          if (lv.available) setL2dDraft(lv.preferences);
        } catch {
          // 未安装 Live2D 时仍可检查手机配对。
        }
        try {
          const ps = await client.phoneSettings();
          setPhoneSetup(ps);
        } catch {
          // 未启用手机插件时由配对区展示未连接状态。
        }
      }, [client]);

      useEffect(() => {
        if (active) void loadAux();
      }, [active, loadAux]);

      useEffect(() => {
        if (!active || !current?.device?.has_preview || !state.online) {
          setPreview(null);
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
            setPreview({ id: current.device!.instance_id, url });
          } catch {
            // 快照会再次触发读取，短暂断开时保留同一设备的上一帧。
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
        };
      }, []);

      useEffect(() => {
        return () => {
          if (previewAudioUrl) URL.revokeObjectURL(previewAudioUrl);
        };
      }, [previewAudioUrl]);

      const handleControl = async (dev: Device, opKey: string, title: string, args: ObjectValue): Promise<void> => {
        if (!state.online || !state.snapshot || dev.revision === null) {
          setCtrlMsg({ device: dev.instance_id, text: "当前未连接本机服务，无法发送控制。" });
          return;
        }
        setCtrlBusy(true);
        setCtrlMsg(null);
        try {
          const finished = await submitAndCheck(client, dev.instance_id, opKey, dev.revision, args, title);
          setCtrlMsg({ device: dev.instance_id, text: finished ? `已收到「${title}」的处理回执。` : `「${title}」正在处理。` });
        } catch (err) {
          setCtrlMsg({ device: dev.instance_id, text: err instanceof Error ? err.message : String(err) });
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
          setPhoneMsg(renew && res.status === "ready" ? "已获取配对二维码。" : null);
        } catch (err) {
          setPhoneMsg(err instanceof Error ? err.message : String(err));
        } finally {
          setPhoneBusy(false);
        }
      };

      const renderCard = (item: OrbitItem): ReactElement => {
        const isSelected = current?.id === item.id && current.kind === item.kind;
        return (
          <button
            key={`${item.kind}:${item.id}`}
            aria-pressed={isSelected}
            type="button"
            className={`sense-card ${item.online ? "online" : ""} ${isSelected ? "selected" : ""}`}
            ref={(node) => {
              if (node) cardNodes.current.set(item.id, node);
              else cardNodes.current.delete(item.id);
            }}
            onPointerEnter={() => setHovered(item.id)}
            onPointerLeave={() => setHovered(null)}
            onFocus={() => setFocused(item.id)}
            onBlur={() => setFocused(null)}
            onClick={() => {
              setSelectedId(item.id);
              setCtrlMsg(null);
            }}
          >
            <span className="sense-card-icon"><PanelIcon name={deviceIcons[item.device?.kind ?? ""] ?? deviceIcons[item.id] ?? deviceIcons[item.kind] ?? "sliders"} size={18} /></span>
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
        <section inert={!active} className="spread poster-senses" data-index="3" aria-label="感官与身体">
          <div className="poster-bg-num center-side" aria-hidden="true">04</div>
          <div className="spread-frame dense-spread spread-senses-dense">
            <div className="senses-orbit-stage poster-orbit dense-orbit">
              <div className="senses-col senses-col-left" data-inner-scroll="true">
                {leftItems.map(renderCard)}
              </div>

              <div className="senses-hub poster-hub">
                <div className="hub-ring lg" aria-hidden="true" />
                <div className="cat-anchor" id="slotCat3" ref={hub} />
                <h2 className="poster-word hub-word">感官</h2>
                <div className="hub-caption mono">{inspecting ? `${inspecting.name} · ${inspecting.status}` : deviceStats}</div>
              </div>

              <div className="senses-col senses-col-right" data-inner-scroll="true">
                {rightItems.map(renderCard)}
              </div>
            </div>

            <div key={current?.id} className="sense-studio-panel dense-console" data-inner-scroll="true">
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
                            aria-label={label}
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
                            aria-label={label}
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
                      {device?.controls.map((ctrl) => {
                        const args: ObjectValue = {};
                        let reason = targetReason(state, device.instance_id, ctrl.key) ?? computerReason(device, ctrl.key);
                        if (device.revision === null) reason = "此设备暂不支持控制。";
                        const vad = voice && ctrl.key === "set_vad_interrupt";
                        if (vad && typeof voice.vad_interrupt_enabled === "boolean") {
                          args.enabled = !voice.vad_interrupt_enabled;
                        }
                        if (voice && ctrl.key === "start") {
                          const chosen = microphones.find((mic) => String(mic.index) === microphone);
                          if (chosen) args.device = chosen.index;
                          if (modes.some((mode) => mode === inputMode)) args.mode = inputMode;
                          if (!chosen || !args.mode) reason = "请先选择麦克风和收听方式。";
                          else if (voice[`${inputMode}_ready`] === false) reason = "所选收听方式暂不可用。";
                        }
                        if (ctrl.fields.some((field) => !(field in args))) reason ??= "所需控制参数尚未就绪。";
                        return (
                          <button key={ctrl.key} type="button" className="ed-btn" title={reason}
                            aria-pressed={vad && typeof voice.vad_interrupt_enabled === "boolean" ? voice.vad_interrupt_enabled : undefined}
                            disabled={ctrlBusy || !!reason}
                            onClick={() => void handleControl(device, ctrl.key, ctrl.title, args)}>
                            {ctrl.title}{vad && typeof voice.vad_interrupt_enabled === "boolean" ? (voice.vad_interrupt_enabled ? " · 已开启" : " · 已关闭") : ""}
                          </button>
                        );
                      })}
                      <button type="button" className="ed-btn" onClick={() => void client.refresh()}>刷新状态</button>
                    </div>
                  </div>
                  {voice && device?.controls.some((ctrl) => ctrl.key === "start") && (
                    <div className="voice-fields">
                      <label>麦克风
                        <select value={microphone} disabled={!microphones.length} onChange={(event) => setMicrophone(event.target.value)}>
                          <option value="">{microphones.length ? "选择麦克风" : "未检测到麦克风"}</option>
                          {microphones.map((mic) => <option key={mic.index} value={mic.index}>{mic.name}</option>)}
                        </select>
                      </label>
                      <label>收听方式
                        <select value={inputMode} disabled={!modes.length} onChange={(event) => setInputMode(event.target.value)}>
                          <option value="">选择收听方式</option>
                          {modes.map((mode) => (
                            <option key={mode} value={mode} disabled={voice[`${mode}_ready`] === false}>
                              {mode === "asr" ? "识别成文字" : "直接听原声"}
                            </option>
                          ))}
                        </select>
                      </label>
                    </div>
                  )}
                  <p className="studio-note" style={{ marginTop: 8 }}>{current.note}</p>
                  {ctrlMsg?.device === current.id && <div role="status" className="inline-ok">{ctrlMsg.text}</div>}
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
                  {preview && preview.id === current.id ? <img className="preview-frame-img" src={preview.url} alt={`${current.name} 最新画面预览`} /> : null}
                </div>
              )}
            </div>
          </div>
        </section>
      );
    }
