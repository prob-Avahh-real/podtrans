(() => {
  const LANGS = {
    zh: { label: "中文原声", audioId: "audio-zh" },
    en: { label: "English", audioId: "audio-en" },
    es: { label: "Español", audioId: "audio-es" },
  };

  const audios = {
    zh: document.getElementById("audio-zh"),
    en: document.getElementById("audio-en"),
    es: document.getElementById("audio-es"),
  };

  const playBtn = document.getElementById("play-btn");
  const seek = document.getElementById("seek");
  const timeReadout = document.getElementById("time-readout");
  const nowLang = document.getElementById("now-lang");
  const ticks = document.getElementById("ticks");
  const captionZh = document.getElementById("caption-zh");
  const captionTr = document.getElementById("caption-tr");
  const segmentsEl = document.getElementById("segments");
  const muteBtn = document.getElementById("mute-btn");
  const volume = document.getElementById("volume");
  const viewBi = document.getElementById("view-bi");
  const viewTri = document.getElementById("view-tri");

  let lang = "zh";
  let view = "bi";
  let segments = [];
  let seeking = false;
  let rate = 1;
  let muted = false;
  let vol = 1;

  function currentAudio() {
    return audios[lang];
  }

  function pad(n) {
    return String(Math.floor(n)).padStart(2, "0");
  }

  function formatTime(sec) {
    if (!Number.isFinite(sec) || sec < 0) sec = 0;
    const m = Math.floor(sec / 60);
    const s = Math.floor(sec % 60);
    return `${pad(m)}:${pad(s)}`;
  }

  function parseSrtTime(ts) {
    const [h, m, rest] = ts.trim().replace(",", ".").split(":");
    return Number(h) * 3600 + Number(m) * 60 + Number(rest);
  }

  function parseSrt(text) {
    return text
      .replace(/\r\n/g, "\n")
      .split(/\n\n+/)
      .map((block) => block.trim())
      .filter(Boolean)
      .map((block) => {
        const lines = block.split("\n").filter((ln) => ln.trim());
        if (lines.length < 2 || !lines[1].includes("-->")) return null;
        const [startS, endS] = lines[1].split("-->");
        return {
          start: parseSrtTime(startS),
          end: parseSrtTime(endS),
          text: lines.slice(2).join("\n").trim(),
        };
      })
      .filter(Boolean);
  }

  function parseTranscript(md) {
    const rows = [];
    for (const line of md.split("\n")) {
      const m = line.match(/^\|\s*(\d+)\s*\|\s*([0-9.]+)-([0-9.]+)s\s*\|\s*(.*?)\s*\|\s*(.*?)\s*\|$/);
      if (!m) continue;
      rows.push({
        index: Number(m[1]),
        start: Number(m[2]),
        end: Number(m[3]),
        zh: m[4],
        translation: m[5],
      });
    }
    return rows;
  }

  function activeSegment(t) {
    if (!segments.length) return null;
    let chosen = segments[0];
    for (const seg of segments) {
      if (t + 0.001 >= seg.start) chosen = seg;
      if (t + 0.001 >= seg.start && t < seg.end) chosen = seg;
    }
    const containing = segments.filter((seg) => t + 0.001 >= seg.start && t < seg.end);
    if (containing.length) return containing[containing.length - 1];
    return chosen;
  }

  function targetLang() {
    return lang === "es" ? "es" : "en";
  }

  function applyMediaState(audio) {
    audio.playbackRate = rate;
    audio.volume = vol;
    audio.muted = muted;
  }

  function setFill(el, ratio) {
    el.style.setProperty("--fill", `${Math.max(0, Math.min(1, ratio)) * 100}%`);
  }

  function renderTicks() {
    ticks.innerHTML = "";
    const duration = currentAudio().duration || 24.744;
    segments.forEach((seg) => {
      const mark = document.createElement("span");
      mark.className = "tick";
      mark.style.left = `${(seg.start / duration) * 100}%`;
      ticks.appendChild(mark);
    });
  }

  function renderTranscript() {
    const tLang = targetLang();
    segmentsEl.innerHTML = "";
    segments.forEach((seg, i) => {
      const li = document.createElement("li");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "segment";
      btn.dataset.index = String(i);
      btn.setAttribute("aria-label", `跳到第 ${i + 1} 段，${formatTime(seg.start)}`);
      const body =
        view === "tri"
          ? `<p class="zh">${escapeHtml(seg.zh)}</p>
             <p class="en"><span class="lang-tag">EN</span>${escapeHtml(seg.en)}</p>
             <p class="es"><span class="lang-tag">ES</span>${escapeHtml(seg.es)}</p>`
          : `<p class="zh">${escapeHtml(seg.zh)}</p>
             <p class="tr"><span class="lang-tag">${tLang.toUpperCase()}</span>${escapeHtml(seg[tLang])}</p>`;
      btn.innerHTML = `<span class="idx">${String(i + 1).padStart(2, "0")}<br>${formatTime(seg.start)}</span><span>${body}</span>`;
      btn.addEventListener("click", () => seekTo(seg.start, true));
      li.appendChild(btn);
      segmentsEl.appendChild(li);
    });
  }

  function escapeHtml(s) {
    return String(s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function highlight(t) {
    const seg = activeSegment(t);
    const buttons = segmentsEl.querySelectorAll(".segment");
    buttons.forEach((btn, i) => {
      const on = seg && segments[i] === seg;
      btn.classList.toggle("is-active", Boolean(on));
      if (on) btn.setAttribute("aria-current", "true");
      else btn.removeAttribute("aria-current");
    });
    if (!seg) {
      captionZh.textContent = "…";
      captionTr.textContent = "";
      return;
    }
    captionZh.textContent = seg.zh;
    if (lang === "zh") {
      captionTr.textContent = `EN  ${seg.en}`;
    } else {
      captionTr.textContent = seg[lang];
    }
  }

  function updateClock() {
    const audio = currentAudio();
    const duration = audio.duration || 0;
    const t = audio.currentTime || 0;
    timeReadout.textContent = `${formatTime(t)} / ${formatTime(duration || 24.744)}`;
    if (!seeking && duration) {
      seek.value = String(Math.round((t / duration) * 1000));
      setFill(seek, t / duration);
    }
    highlight(t);
  }

  function setPlayingUi(playing) {
    playBtn.classList.toggle("is-playing", playing);
    playBtn.setAttribute("aria-label", playing ? "暂停" : "播放");
  }

  async function playCurrent() {
    const audio = currentAudio();
    applyMediaState(audio);
    try {
      await audio.play();
      setPlayingUi(true);
    } catch (err) {
      setPlayingUi(false);
      captionTr.textContent = "浏览器阻止了自动播放，请再点一次播放。";
    }
  }

  function pauseAll() {
    Object.values(audios).forEach((audio) => audio.pause());
    setPlayingUi(false);
  }

  function seekTo(time, andPlay) {
    const audio = currentAudio();
    const duration = audio.duration || time;
    audio.currentTime = Math.max(0, Math.min(time, duration || time));
    updateClock();
    if (andPlay) playCurrent();
  }

  async function switchLang(next) {
    if (!LANGS[next] || next === lang) return;
    const prev = currentAudio();
    const t = prev.currentTime || 0;
    const wasPlaying = !prev.paused && !prev.ended;
    prev.pause();
    lang = next;
    document.querySelectorAll(".lang-btn").forEach((btn) => {
      const on = btn.dataset.lang === lang;
      btn.classList.toggle("is-active", on);
      btn.setAttribute("aria-selected", on ? "true" : "false");
    });
    nowLang.textContent = LANGS[lang].label;
    const audio = currentAudio();
    applyMediaState(audio);
    const applyTime = () => {
      const duration = audio.duration || prev.duration || t;
      try {
        audio.currentTime = Math.max(0, Math.min(t, duration));
      } catch (err) {
        /* some browsers reject seeks before metadata; retry below */
      }
    };
    if (audio.readyState >= 1) applyTime();
    else audio.addEventListener("loadedmetadata", applyTime, { once: true });
    applyTime();
    renderTicks();
    renderTranscript();
    updateClock();
    if (wasPlaying) await playCurrent();
    else setPlayingUi(false);
    applyTime();
  }

  function bindAudio(audio) {
    audio.addEventListener("timeupdate", () => {
      if (audio === currentAudio()) updateClock();
    });
    audio.addEventListener("loadedmetadata", () => {
      if (audio === currentAudio()) {
        renderTicks();
        updateClock();
      }
    });
    audio.addEventListener("ended", () => {
      if (audio === currentAudio()) setPlayingUi(false);
    });
    audio.addEventListener("play", () => {
      if (audio === currentAudio()) setPlayingUi(true);
    });
    audio.addEventListener("pause", () => {
      if (audio === currentAudio() && audio.paused) setPlayingUi(false);
    });
  }

  async function loadData() {
    const [enSrt, esSrt, enMd, esMd] = await Promise.all([
      fetch("./assets/podcast.en.srt").then((r) => {
        if (!r.ok) throw new Error("podcast.en.srt");
        return r.text();
      }),
      fetch("./assets/podcast.es.srt").then((r) => {
        if (!r.ok) throw new Error("podcast.es.srt");
        return r.text();
      }),
      fetch("./assets/transcript.en.md").then((r) => {
        if (!r.ok) throw new Error("transcript.en.md");
        return r.text();
      }),
      fetch("./assets/transcript.es.md").then((r) => {
        if (!r.ok) throw new Error("transcript.es.md");
        return r.text();
      }),
    ]);
    const enCues = parseSrt(enSrt);
    const esCues = parseSrt(esSrt);
    const enRows = parseTranscript(enMd);
    const esRows = parseTranscript(esMd);
    if (enCues.length !== 11 || esCues.length !== 11 || enRows.length !== 11) {
      throw new Error("expected 11 segments");
    }
    segments = enCues.map((cue, i) => ({
      start: cue.start,
      end: Math.max(cue.end, enRows[i].end),
      zh: enRows[i].zh,
      en: cue.text || enRows[i].translation,
      es: (esCues[i] && esCues[i].text) || esRows[i].translation,
    }));
    renderTicks();
    renderTranscript();
    updateClock();
  }

  playBtn.addEventListener("click", () => {
    const audio = currentAudio();
    if (audio.paused) playCurrent();
    else {
      audio.pause();
      setPlayingUi(false);
    }
  });

  seek.addEventListener("pointerdown", () => {
    seeking = true;
  });
  seek.addEventListener("input", () => {
    const audio = currentAudio();
    const duration = audio.duration || 0;
    const t = (Number(seek.value) / 1000) * duration;
    setFill(seek, Number(seek.value) / 1000);
    timeReadout.textContent = `${formatTime(t)} / ${formatTime(duration)}`;
    highlight(t);
  });
  seek.addEventListener("change", () => {
    const audio = currentAudio();
    const duration = audio.duration || 0;
    audio.currentTime = (Number(seek.value) / 1000) * duration;
    seeking = false;
    updateClock();
  });
  seek.addEventListener("pointerup", () => {
    seeking = false;
  });

  document.querySelectorAll(".lang-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchLang(btn.dataset.lang));
  });

  document.querySelectorAll(".speed button").forEach((btn) => {
    btn.addEventListener("click", () => {
      rate = Number(btn.dataset.rate);
      Object.values(audios).forEach(applyMediaState);
      document.querySelectorAll(".speed button").forEach((b) => b.classList.toggle("is-active", b === btn));
    });
  });

  volume.addEventListener("input", () => {
    vol = Number(volume.value);
    if (vol > 0) muted = false;
    muteBtn.classList.toggle("is-muted", muted || vol === 0);
    muteBtn.setAttribute("aria-pressed", muted || vol === 0 ? "true" : "false");
    Object.values(audios).forEach(applyMediaState);
    setFill(volume, vol);
  });

  muteBtn.addEventListener("click", () => {
    muted = !muted;
    muteBtn.classList.toggle("is-muted", muted);
    muteBtn.setAttribute("aria-pressed", muted ? "true" : "false");
    muteBtn.setAttribute("aria-label", muted ? "取消静音" : "静音");
    Object.values(audios).forEach(applyMediaState);
  });

  viewBi.addEventListener("click", () => {
    view = "bi";
    viewBi.classList.add("is-active");
    viewTri.classList.remove("is-active");
    renderTranscript();
    updateClock();
  });
  viewTri.addEventListener("click", () => {
    view = "tri";
    viewTri.classList.add("is-active");
    viewBi.classList.remove("is-active");
    renderTranscript();
    updateClock();
  });

  document.querySelectorAll(".copy-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const id = btn.dataset.copy === "agent" ? "snippet-agent" : "snippet-install";
      const text = document.getElementById(id).innerText;
      try {
        await navigator.clipboard.writeText(text);
        btn.textContent = "已复制";
        setTimeout(() => {
          btn.textContent = "复制";
        }, 1200);
      } catch (err) {
        btn.textContent = "复制失败";
      }
    });
  });

  document.addEventListener("keydown", (ev) => {
    const tag = (ev.target && ev.target.tagName) || "";
    const typing = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
    if (typing) return;
    if (ev.code === "Space") {
      if (tag === "BUTTON" || tag === "A") return;
      ev.preventDefault();
      playBtn.click();
    } else if (ev.code === "ArrowRight") {
      ev.preventDefault();
      seekTo((currentAudio().currentTime || 0) + 2, false);
    } else if (ev.code === "ArrowLeft") {
      ev.preventDefault();
      seekTo((currentAudio().currentTime || 0) - 2, false);
    } else if (ev.key === "m" || ev.key === "M") {
      muteBtn.click();
    } else if (ev.key === "1") {
      switchLang("zh");
    } else if (ev.key === "2") {
      switchLang("en");
    } else if (ev.key === "3") {
      switchLang("es");
    }
  });

  Object.values(audios).forEach((audio) => {
    applyMediaState(audio);
    bindAudio(audio);
  });
  setFill(volume, 1);
  setFill(seek, 0);

  loadData().catch((err) => {
    captionZh.textContent = "字幕加载失败";
    captionTr.textContent = String(err.message || err);
  });
})();
