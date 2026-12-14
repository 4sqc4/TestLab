(function () {
  "use strict";

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

  // Мобильное меню
  const sidebar = $("#sidebar");
  const openSidebar = () => {
    if (!sidebar) return;
    sidebar.classList.add("is-open");
    document.body.classList.add("sidebar-visible");
  };
  const closeSidebar = () => {
    if (!sidebar) return;
    sidebar.classList.remove("is-open");
    document.body.classList.remove("sidebar-visible");
  };
  $$("[data-sidebar-open]").forEach((btn) => btn.addEventListener("click", openSidebar));
  $$("[data-sidebar-close]").forEach((el) => el.addEventListener("click", closeSidebar));

  // Закрытие уведомлений
  $$("[data-dismiss]").forEach((btn) => {
    btn.addEventListener("click", () => btn.closest(".flash")?.remove());
  });

  // Показать/скрыть пароль
  $$("[data-toggle-password]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const field = btn.closest(".field")?.querySelector("[data-password-input]");
      if (!field) return;
      const show = field.type === "password";
      field.type = show ? "text" : "password";
      btn.innerHTML = show
        ? '<svg class="icon" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m3 3 18 18M10.6 5.1A10 10 0 0 1 12 5c6 0 10 7 10 7a17 17 0 0 1-3 4M6 7a17 17 0 0 0-4 5s4 7 10 7c1.6 0 3-.3 4.3-.9"/></svg>'
        : '<svg class="icon" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12Z"/><circle cx="12" cy="12" r="3"/></svg>';
      btn.setAttribute("aria-label", show ? "Скрыть пароль" : "Показать пароль");
    });
  });

  // Демо-доступ: аккуратно подставить данные в форму
  $$("[data-fill-login]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const email = $("#loginEmail");
      const password = $("[data-password-input]");
      if (email) email.value = btn.dataset.fillLogin || "";
      if (password) password.value = btn.dataset.password || "";
      password?.focus();
    });
  });

  // Подтверждение опасных действий (удаление вопроса)
  $$("form[data-confirm]").forEach((form) => {
    form.addEventListener("submit", (event) => {
      if (!window.confirm(form.dataset.confirm || "Подтвердите действие.")) {
        event.preventDefault();
      }
    });
  });

  // Подсветка текущего вопроса и прогресс ответов
  const testForm = $("#testForm");
  if (testForm) {
    const total = Number(testForm.dataset.total || 0);
    const radios = $$('input[type="radio"]', testForm);
    const navItems = $$(".test-nav__item", testForm);
    const cards = $$(".question-card", testForm);
    const countEl = $("#answeredCount");
    const modal = $("#submitModal");
    const modalText = $("#modalText");
    const confirmBtn = $("#confirmSubmit");
    let forceSubmit = false;

    const answeredIds = () => new Set(
      radios.filter((input) => input.checked).map((input) => input.name)
    );

    const updateProgress = () => {
      const names = answeredIds();
      if (countEl) countEl.textContent = String(names.size);
      navItems.forEach((item, index) => {
        item.classList.toggle("is-done", names.size > 0 && isQuestionAnswered(index + 1));
      });
    };

    const isQuestionAnswered = (position) => {
      const card = cards[position - 1];
      const qid = card?.dataset.questionId;
      return qid ? !!testForm.querySelector(`input[name="q_${qid}"]:checked`) : false;
    };

    radios.forEach((radio) => radio.addEventListener("change", updateProgress));

    // Текущий вопрос при прокрутке
    let raf = null;
    const markCurrent = () => {
      if (!cards.length) return;
      let current = 0;
      const marker = 150;
      cards.forEach((card, index) => {
        if (card.getBoundingClientRect().top <= marker) current = index;
      });
      navItems.forEach((item, index) => item.classList.toggle("is-current", index === current));
    };
    const onScroll = () => {
      if (raf) return;
      raf = window.requestAnimationFrame(() => {
        markCurrent();
        raf = null;
      });
    };
    window.addEventListener("scroll", onScroll, { passive: true });
    markCurrent();
    updateProgress();

    // Таймер
    const timer = $("#timer");
    const timerValue = $("#timerValue");
    const deadline = Number(timer?.dataset.deadline || 0);
    let timerId = null;

    const renderTimer = () => {
      if (!timerValue || !deadline) return;
      const left = Math.max(0, deadline - Math.floor(Date.now() / 1000));
      const minutes = Math.floor(left / 60);
      const seconds = left % 60;
      timerValue.textContent = `${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}`;
      timer?.classList.toggle("is-low", left <= 300);
      if (left <= 0) {
        window.clearInterval(timerId);
        if (!forceSubmit) {
          forceSubmit = true;
          testForm.submit();
        }
      }
    };
    if (timerValue) {
      renderTimer();
      timerId = window.setInterval(renderTimer, 1000);
    }

    // Подтверждение завершения
    const openModal = () => {
      if (!modal) return;
      const answered = answeredIds().size;
      if (modalText) {
        if (answered < total) {
          modalText.textContent = `Отвечено ${answered} из ${total}. Неотвеченные вопросы будут засчитаны как ошибки.`;
        } else {
          modalText.textContent = `Вы ответили на все ${total} вопросов. После завершения изменить ответы будет нельзя.`;
        }
      }
      modal.hidden = false;
      confirmBtn?.focus();
    };
    const closeModal = () => {
      if (modal) modal.hidden = true;
    };

    testForm.addEventListener("submit", (event) => {
      if (forceSubmit) return;
      event.preventDefault();
      openModal();
    });
    confirmBtn?.addEventListener("click", () => {
      forceSubmit = true;
      closeModal();
      testForm.submit();
    });
    $$("[data-modal-close]", modal || document).forEach((el) => el.addEventListener("click", closeModal));
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        closeModal();
        closeSidebar();
      }
    });
  }
})();
