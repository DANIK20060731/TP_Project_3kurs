const generationForm = document.querySelector("[data-defense-generation]");
const generationButton = generationForm.querySelector('button[type="submit"]');
const generationProgress = generationForm.querySelector("[data-generation-progress]");

generationForm.addEventListener("submit", () => {
    generationButton.disabled = true;
    generationProgress.textContent = "Генерация выполняется. Дождитесь ответа.";
});

window.addEventListener("pageshow", () => {
    generationButton.disabled = false;
    generationProgress.textContent = "";
});

for (const group of generationForm.querySelectorAll(".source-group")) {
    const count = group.querySelector("[data-selected-count]");
    const updateCount = () => {
        count.textContent = group.querySelectorAll('input[name="source"]:checked').length;
    };
    group.addEventListener("change", updateCount);
    window.addEventListener("pageshow", updateCount);
    updateCount();
}
