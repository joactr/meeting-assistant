(() => {
  "use strict";

  const root = document.documentElement;
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

  // Theme toggle (Midnight dark by default, optional Light colourway per DESIGN.md)
  const themeBtn = document.getElementById("theme-toggle");
  const applyTheme = (theme) => {
    if (theme === "light") {
      root.setAttribute("data-theme", "light");
    } else {
      root.removeAttribute("data-theme");
    }
    if (themeBtn) {
      const isLight = theme === "light";
      themeBtn.setAttribute("aria-pressed", String(isLight));
      themeBtn.textContent = isLight ? "Dark" : "Light";
    }
  };

  try {
    const saved = localStorage.getItem("ma-site-theme");
    if (saved === "light" || saved === "dark") {
      applyTheme(saved);
    }
  } catch {
    // Storage unavailable; keep default Midnight theme.
  }

  if (themeBtn) {
    themeBtn.addEventListener("click", () => {
      const next = root.getAttribute("data-theme") === "light" ? "dark" : "light";
      applyTheme(next);
      try {
        localStorage.setItem("ma-site-theme", next);
      } catch {
        // Ignore storage write errors.
      }
    });
  }

  // Hero media toggle: animated demo vs still frame (defaults to still when reduced motion is enabled)
  const heroImg = document.getElementById("hero-media");
  const heroModeBtns = document.querySelectorAll("[data-hero-mode]");
  const setHeroMode = (mode) => {
    if (!heroImg) return;
    const isDemo = mode === "demo";
    const src = isDemo ? heroImg.dataset.demoSrc : heroImg.dataset.stillSrc;
    const alt = isDemo ? heroImg.dataset.demoAlt : heroImg.dataset.stillAlt;
    if (src && heroImg.getAttribute("src") !== src) {
      heroImg.setAttribute("src", src);
    }
    if (alt) {
      heroImg.setAttribute("alt", alt);
    }
    heroModeBtns.forEach((btn) => {
      btn.setAttribute("aria-pressed", String(btn.dataset.heroMode === mode));
    });
  };

  if (heroImg && heroModeBtns.length > 0) {
    setHeroMode(reducedMotion.matches ? "still" : "demo");
    heroModeBtns.forEach((btn) => {
      btn.addEventListener("click", () => {
        setHeroMode(btn.dataset.heroMode === "still" ? "still" : "demo");
      });
    });
  }

  // Screenshot walkthrough tabs
  const tabs = Array.from(document.querySelectorAll("[data-tour-tab]"));
  const panels = Array.from(document.querySelectorAll("[data-tour-panel]"));

  const activateTour = (index, moveFocus = false) => {
    if (tabs.length === 0) return;
    const safeIndex = ((index % tabs.length) + tabs.length) % tabs.length;
    tabs.forEach((tab, i) => {
      const selected = i === safeIndex;
      tab.setAttribute("aria-selected", String(selected));
      tab.tabIndex = selected ? 0 : -1;
      if (selected && moveFocus) tab.focus();
    });
    panels.forEach((panel, i) => {
      panel.hidden = i !== safeIndex;
    });
  };

  tabs.forEach((tab, i) => {
    tab.addEventListener("click", () => activateTour(i));
    tab.addEventListener("keydown", (event) => {
      if (event.key === "ArrowRight") {
        event.preventDefault();
        activateTour(i + 1, true);
      } else if (event.key === "ArrowLeft") {
        event.preventDefault();
        activateTour(i - 1, true);
      } else if (event.key === "Home") {
        event.preventDefault();
        activateTour(0, true);
      } else if (event.key === "End") {
        event.preventDefault();
        activateTour(tabs.length - 1, true);
      }
    });
  });

  document.querySelectorAll("[data-tour-step]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const current = tabs.findIndex((t) => t.getAttribute("aria-selected") === "true");
      const delta = btn.dataset.tourStep === "prev" ? -1 : 1;
      activateTour((current === -1 ? 0 : current) + delta, true);
    });
  });

  // Lightbox for full-size screenshot inspection
  const lightbox = document.getElementById("lightbox");
  const lightboxImg = document.getElementById("lightbox-img");
  const lightboxTitle = document.getElementById("lightbox-title");
  const lightboxClose = document.getElementById("lightbox-close");
  let lastTrigger = null;

  if (lightbox && lightboxImg && lightboxTitle) {
    document.querySelectorAll("[data-zoom-src]").forEach((trigger) => {
      trigger.addEventListener("click", () => {
        lastTrigger = trigger;
        lightboxImg.src = trigger.dataset.zoomSrc || "";
        lightboxImg.alt = trigger.dataset.zoomAlt || "";
        lightboxTitle.textContent = trigger.dataset.zoomTitle || "";
        if (typeof lightbox.showModal === "function") {
          lightbox.showModal();
        }
      });
    });

    if (lightboxClose) {
      lightboxClose.addEventListener("click", () => lightbox.close());
    }

    lightbox.addEventListener("click", (event) => {
      if (event.target === lightbox) {
        lightbox.close();
      }
    });

    lightbox.addEventListener("close", () => {
      if (lastTrigger && typeof lastTrigger.focus === "function") {
        lastTrigger.focus();
      }
    });
  }
})();
