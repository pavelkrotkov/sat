/* satprep progressive enhancement.
 *
 * One file, no build step, no CDN — the box serves this on a LAN and must not
 * depend on the internet being up. Every behaviour here is an enhancement:
 * the markup it attaches to already works with JavaScript disabled, because
 * each confidence control is a real submit button carrying its own value.
 *
 * What this adds:
 *   - the drill timer, and the elapsed_ms the server records
 *   - keyboard shortcuts: A-D to choose, 1-3 for confidence, Enter to advance
 */

(function () {
  "use strict";

  function clockText(ms) {
    var seconds = Math.floor(ms / 1000);
    return Math.floor(seconds / 60) + ":" + String(seconds % 60).padStart(2, "0");
  }

  function paceText(delta) {
    if (Math.abs(delta) < 1000) return "On pace";
    return clockText(Math.abs(delta)) + (delta > 0 ? " ahead" : " behind");
  }

  var timing = document.getElementById("answer-time");
  if (timing) startAnswerTimer(timing);

  function startAnswerTimer(panel) {
    var elapsed = document.getElementById("elapsed_ms");
    var timer = document.getElementById("timer");
    var total = document.getElementById("active-total");
    var pace = document.getElementById("pace");
    // A retry has the same revision. A successful mock save advances it.
    var revision = elapsed.form.elements.namedItem("revision");
    var version = revision ? revision.value : "drill";
    var key = "answer:" + location.pathname;
    var saved = 0;
    try {
      var prior = (sessionStorage.getItem(key) || "").split(":");
      if (prior[0] === version) saved = Number(prior[1]) || 0;
    } catch (_) { /* Storage may be disabled. */ }
    var started = document.hidden ? null : performance.now();
    function active() {
      return Math.floor(saved + (started === null ? 0 : performance.now() - started));
    }
    function tick() {
      var ms = active();
      var sum = Number(panel.dataset.total) + ms;
      timer.textContent = clockText(Number(panel.dataset.current) + ms);
      total.textContent = clockText(sum);
      if (pace) pace.textContent = paceText(Number(panel.dataset.target) - sum);
    }
    function pause() {
      saved = active();
      started = null;
      try {
        sessionStorage.setItem(key, version + ":" + saved);
      } catch (_) { /* Timing still works until a reload. */ }
    }
    function resume() {
      if (!document.hidden && started === null) started = performance.now();
      tick();
    }
    document.addEventListener("visibilitychange", function () {
      if (document.hidden) pause();
      else resume();
    });
    window.addEventListener("pagehide", pause);
    window.addEventListener("pageshow", function (event) {
      // A cached form may have been accepted since this page was rendered.
      if (event.persisted && elapsed.value !== "0") location.reload();
      else resume();
    });
    elapsed.form.addEventListener("submit", function () {
      pause();
      elapsed.value = String(saved);
    });
    panel.hidden = false;
    tick();
    setInterval(tick, 1000);
  }

  var mockClock = document.getElementById("mock-clock");
  if (mockClock) startCountdown(mockClock);

  function startCountdown(clock) {
    // The server sampled the clock between requestStart and responseStart.
    // Display the lower bound, but wait for the upper bound before fetching results.
    var navigation = performance.getEntriesByType("navigation")[0];
    var remaining = Number(clock.dataset.remainingMs);
    var wall = document.getElementById("wall-time");
    var pace = document.getElementById("wall-pace");
    var origin = Date.now() - performance.now();
    var deadline = navigation ? origin + navigation.requestStart + remaining : Date.now() + remaining;
    var resultsAt = navigation ? origin + navigation.responseStart + remaining : deadline;
    function tick() {
      var now = Date.now();
      var seconds = Math.max(0, Math.ceil((deadline - now) / 1000));
      clock.textContent = clockText(seconds * 1000);
      var used = Number(clock.dataset.duration) - Math.max(0, deadline - now);
      wall.textContent = clockText(used);
      if (pace) pace.textContent = paceText(Number(clock.dataset.target) - used);
      if (now >= resultsAt) {
        clearInterval(timer);
        window.removeEventListener("pageshow", tick);
        window.location.replace(clock.dataset.results);
      }
    }
    var timer = setInterval(tick, 1000);
    window.addEventListener("pageshow", tick);
    tick();
  }

  var form = document.getElementById("answer-form");
  if (form) enhanceQuestion(form);

  var advance = document.getElementById("advance");
  if (advance) enhanceFeedback(advance);

  function enhanceQuestion(form) {
    var hints = document.getElementById("answer-keys");
    if (hints) hints.hidden = false;
    var choices = Array.prototype.slice.call(
      form.querySelectorAll('input[name="letter"]')
    );
    var confidence = Array.prototype.slice.call(form.querySelectorAll(".conf-btn"));

    document.addEventListener("keydown", function (event) {
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      // never steal a keystroke aimed at a field the student is typing in
      var tag = (event.target.tagName || "").toLowerCase();
      if (tag === "input" && event.target.type !== "radio") return;
      if (tag === "textarea" || tag === "select") return;

      // Enter on a radio otherwise submits the first confidence button.
      if (event.key === "Enter" && choices.includes(event.target)) {
        event.preventDefault();
        return;
      }
      var key = event.key.toUpperCase();

      var choice = choices.filter(function (input) {
        return input.value.toUpperCase() === key;
      })[0];
      if (choice) {
        event.preventDefault();
        choice.checked = true;
        choice.focus();
        // :has(input:checked) is CSS-only, but assistive tech and any listener
        // need the event a real click would have produced.
        choice.dispatchEvent(new Event("change", { bubbles: true }));
        return;
      }

      if (key >= "1" && key <= "3") {
        var button = confidence.filter(function (b) {
          return b.value === key;
        })[0];
        // Submitting without a choice would fail `required` validation and
        // leave the student staring at a native bubble; nudge instead.
        if (button && choices.some(function (c) { return c.checked; })) {
          event.preventDefault();
          button.click();
        }
      }
    });
  }

  function enhanceFeedback(link) {
    var hints = document.getElementById("advance-keys");
    if (hints) hints.hidden = false;
    document.addEventListener("keydown", function (event) {
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      if (event.key === "Enter" || event.key === " ") {
        // Enter on a focused control already does the right thing; only take
        // over when nothing in particular is focused.
        if (document.activeElement && document.activeElement !== document.body) return;
        event.preventDefault();
        link.click();
      }
    });
  }
})();
