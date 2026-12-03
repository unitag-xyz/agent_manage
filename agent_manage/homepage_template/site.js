(() => {
  const form = document.querySelector("#project-search");
  const input = document.querySelector("#query");
  const results = document.querySelector("#search-status");
  const empty = document.querySelector("#empty");
  const clear = document.querySelector("#clear-search");
  const toolbar = document.querySelector('.project-toolbar');
  const portfolioEmpty = document.querySelector('#portfolio-empty');
  const hint = document.querySelector('#projects-hint');
  const allSections = Array.from(document.querySelectorAll(".category"), (section) => ({
    section,
    link: document.querySelector(`.category-nav a[href="#${section.id}"]`),
    cards: Array.from(section.querySelectorAll("[data-project]"), (card) => ({
      card,
      text: card.textContent.toLowerCase().replace(/\s+/g, " "),
    })),
  }));
  const sections = allSections.filter(({ cards }) => cards.length > 0);
  const extras = [document.querySelector("#more"), document.querySelector("#images")].filter(Boolean);
  const moreLink = document.querySelector('.category-nav a[href="#more"]');
  const hasProjects = sections.length > 0;
  if (portfolioEmpty) portfolioEmpty.hidden = hasProjects;
  if (hint) hint.hidden = !hasProjects;
  if (toolbar) toolbar.hidden = !hasProjects;
  for (const { section, link, cards } of allSections) {
    if (cards.length === 0 && !extras.includes(section)) {
      section.hidden = true;
      if (link) link.hidden = true;
    }
  }
  if (!hasProjects) {
    form.hidden = true;
    empty.hidden = true;
    return;
  }

  function update() {
    const tokens = input.value.toLowerCase().trim().split(/\s+/).filter(Boolean);
    let found = 0;
    for (const { section, link, cards } of sections) {
      let count = 0;
      for (const { card, text } of cards) {
        const matched = tokens.every((token) => text.includes(token));
        card.hidden = !matched;
        if (matched) count += 1;
      }
      section.hidden = count === 0;
      if (link) link.hidden = count === 0;
      found += count;
    }
    document.querySelector(".category-nav").hidden = found === 0;
    const searching = tokens.length > 0;
    extras.forEach((section) => { section.hidden = searching; });
    if (moreLink) moreLink.hidden = searching;
    empty.hidden = found > 0;
    results.textContent = tokens.length ? `找到 ${found} 个作品` : "";
  }

  function reset() {
    input.value = "";
    update();
    input.focus();
  }

  form.addEventListener("submit", (event) => event.preventDefault());
  input.addEventListener("input", update);
  input.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && input.value) {
      event.preventDefault();
      reset();
    }
  });
  clear.addEventListener("click", reset);
  form.hidden = false;
  update();
})();
