(() => {
  const clock = document.getElementById("mock-clock");
  const deadline = Date.now() + Number(clock.dataset.seconds) * 1000;
  function tick() {
    const seconds = Math.ceil((deadline - Date.now()) / 1000);
    if (seconds <= 0) {
      location.reload();
      return;
    }
    clock.textContent = Math.floor(seconds / 60) + ":" + String(seconds % 60).padStart(2, "0");
  }
  window.addEventListener("pageshow", tick);
  setInterval(tick, 1000);

  const form = document.getElementById("mock-answer");
  form?.addEventListener("change", () => form.requestSubmit(document.getElementById("mock-save")));
})();
