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
