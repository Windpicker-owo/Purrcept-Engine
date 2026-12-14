import { createRoot } from "react-dom/client";
    import { App, type SubjectSummary } from "./App";
    import { normalizePalette, normalizeVariant } from "./cat3d/engine";
    import { PanelClient } from "./client";
    import "./editorial.css";

    const element = document.getElementById("root");
    if (element === null) throw new Error("面板入口缺失。");

    const storage = {
      getItem: (key: string): string | null => window.sessionStorage.getItem(key),
      setItem: (key: string, value: string): void => window.sessionStorage.setItem(key, value),
    };
    const root = createRoot(element);

    interface RawSubjectsResponse {
      subjects: { subject_id: string; phase?: string }[];
      profiles?: Record<string, { name?: string; mascot_variant?: string; mascot_palette?: string }>;
      default: string;
      manifest?: boolean;
    }

    const makeClient = (subjectId: string | null): PanelClient =>
      new PanelClient((path, init) => fetch(path, init), storage, () => crypto.randomUUID(), subjectId);

    async function openPanel(): Promise<void> {
      try {
        const response = await fetch("/api/subjects", { cache: "no-store", signal: AbortSignal.timeout(8000) });
        let subjects: string[] = [];
        let subjectInfos: SubjectSummary[] = [];
        let selected: string | null = null;
        if (response.status !== 404) {
          if (!response.ok) throw new Error(`HTTP ${response.status}`);
          const data = (await response.json()) as RawSubjectsResponse;
          subjects = data.subjects.map((item) => item.subject_id);
          const profiles = data.profiles ?? {};
          subjectInfos = data.subjects.map((item) => {
            const prof = profiles[item.subject_id];
            return {
              subjectId: item.subject_id,
              name: prof?.name?.trim() || item.subject_id,
              mascotVariant: normalizeVariant(prof?.mascot_variant),
              mascotPalette: normalizePalette(prof?.mascot_palette),
              phase: item.phase ?? "running",
            };
          });
          const requested = new URLSearchParams(window.location.search).get("subject");
          if (data.manifest || subjects.length > 1 || data.default !== "default") {
            selected = requested && subjects.includes(requested) ? requested : data.default;
          }
        }
        const client = makeClient(selected);
        root.render(<App client={client} subjects={subjects} subjectInfos={subjectInfos} createClient={makeClient} />);
      } catch (error) {
        root.render(
          <main className="ed-boot-error">
            <p role="alert">主体列表读取失败：{String(error)}</p>
            <button type="button" className="ed-btn" onClick={openPanel}>重试</button>
          </main>,
        );
      }
    }

    void openPanel();
    