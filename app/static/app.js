document.addEventListener("DOMContentLoaded", () => {
    checkAuthentication();
    setupSourceMode();
});

let loadingTimer = null;

async function readJsonResponse(response) {
    const responseText = await response.text();
    try {
        return JSON.parse(responseText);
    } catch (error) {
        if (!(error instanceof SyntaxError)) {
            throw error;
        }
        const contentType = response.headers.get("content-type") || "nieznany typ";
        throw new Error(
            `Serwer zwrócił nieprawidłową odpowiedź (HTTP ${response.status}, ${contentType}). Sprawdź logi Rendera.`
        );
    }
}

function showLoadingView(title, message) {
    const loadingView = document.getElementById("loadingView");
    document.getElementById("loadingTitle").innerText = title;
    document.getElementById("loadingMessage").innerText = message;
    loadingView.classList.remove("hidden");
}

function hideLoadingView() {
    document.getElementById("loadingView").classList.add("hidden");
}

function startLoadingSequence(stages) {
    stopLoadingSequence();
    let current = 0;
    const steps = Array.from(document.querySelectorAll(".loading-step"));
    const title = document.getElementById("loadingTitle");
    const message = document.getElementById("loadingMessage");

    const renderStage = () => {
        steps.forEach((step, index) => {
            step.classList.toggle("active", index === current);
            step.classList.toggle("complete", index < current);
        });
        if (stages[current]) {
            title.innerText = stages[current][0];
            message.innerText = stages[current][1];
        }
        current = (current + 1) % stages.length;
    };

    renderStage();
    loadingTimer = window.setInterval(renderStage, 2400);
}

function stopLoadingSequence() {
    if (loadingTimer) {
        window.clearInterval(loadingTimer);
        loadingTimer = null;
    }
}

async function checkAuthentication() {
    const response = await fetch("/auth/status");
    const data = await readJsonResponse(response);
    setAuthenticatedState(data.authenticated);
}

async function login(event) {
    event.preventDefault();
    const loginError = document.getElementById("loginError");
    const loginButton = document.getElementById("loginButton");
    loginError.innerText = "";
    loginButton.disabled = true;
    loginButton.innerText = "Logowanie...";

    try {
        const response = await fetch("/login", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                username: document.getElementById("username").value,
                password: document.getElementById("password").value
            })
        });

        const data = await readJsonResponse(response);
        if (!response.ok) {
            loginError.innerText = data.detail || "Logowanie nie powiodło się.";
            return;
        }

        window.location.reload();
    } catch (error) {
        loginError.innerText = error.message || "Nie udało się połączyć z serwerem.";
        console.error(error);
    } finally {
        loginButton.disabled = false;
        loginButton.innerText = "Zaloguj się";
    }
}

async function logout() {
    await fetch("/logout", { method: "POST" });
    setAuthenticatedState(false);
}

function setAuthenticatedState(authenticated) {
    document.getElementById("loginCard").classList.toggle("hidden", authenticated);
    document.getElementById("analyzerCard").classList.toggle("hidden", !authenticated);
    document.getElementById("logoutButton").classList.toggle("hidden", !authenticated);
    if (!authenticated) {
        document.getElementById("result").classList.add("hidden");
    }
}

function setupSourceMode() {
    document.querySelectorAll('input[name="sourceMode"]').forEach((radio) => {
        radio.addEventListener("change", updateSourceFields);
    });
    document.getElementById("youtubeUrl").addEventListener("input", (event) => {
        if (event.currentTarget.value.trim()) {
            document.getElementById("mediaFile").value = "";
        }
    });
    document.getElementById("mediaFile").addEventListener("change", (event) => {
        if (event.currentTarget.files.length) {
            document.getElementById("youtubeUrl").value = "";
        }
    });
    updateSourceFields();
}

function updateSourceFields() {
    const sourceMode = document.querySelector('input[name="sourceMode"]:checked').value;
    const isMediaMode = sourceMode === "media";
    const hasAnalysisResult = Boolean(document.getElementById("resultText").innerText);
    document.getElementById("textSource").classList.toggle("hidden", sourceMode !== "text");
    document.getElementById("fileSource").classList.toggle("hidden", sourceMode !== "file");
    document.getElementById("analysisOptions").classList.toggle("hidden", isMediaMode);
    document.getElementById("mediaSource").classList.toggle("hidden", !isMediaMode);
    document.getElementById("analysisStatus").classList.toggle(
        "hidden",
        isMediaMode || !document.getElementById("analysisStatus").innerText
    );
    document.getElementById("result").classList.toggle("hidden", isMediaMode || !hasAnalysisResult);
}

async function analyzeDocument() {
    const fileInput = document.getElementById("documentFile");
    const documentInput = document.getElementById("document");
    const questionsInput = document.getElementById("questions");
    const analyzeButton = document.getElementById("analyzeButton");
    const analyzeError = document.getElementById("analyzeError");
    const analysisForm = document.getElementById("analysisForm");
    const analysisStatus = document.getElementById("analysisStatus");
    const result = document.getElementById("result");
    const resultText = document.getElementById("resultText");
    const newAnalysisButton = document.getElementById("newAnalysisButton");

    const sourceMode = document.querySelector('input[name="sourceMode"]:checked').value;
    analyzeError.innerText = "";
    newAnalysisButton.classList.add("hidden");
    if (sourceMode === "file" && !fileInput.files.length) {
        analyzeError.innerText = "Wybierz plik PDF.";
        return;
    }
    if (sourceMode === "text" && !documentInput.value.trim()) {
        analyzeError.innerText = "Wklej treść dokumentu.";
        return;
    }
    if (!questionsInput.value.trim()) {
        analyzeError.innerText = "Podaj przynajmniej jedno pytanie.";
        return;
    }

    result.classList.remove("hidden");
    resultText.replaceChildren();
    showLoadingView("Analizuję dokument", "Łączę fakty z treści i przygotowuję odpowiedzi.");
    startLoadingSequence([
        ["Przygotowanie dokumentu", "Wczytywanie treści i fragmentów"],
        ["Analiza pytania", "Wyszukiwanie istotnych informacji"],
        ["Synteza odpowiedzi", "Generowanie gotowego raportu"]
    ]);
    analysisForm.classList.add("collapsed");
    analysisStatus.classList.remove("hidden");
    analysisStatus.innerText = "Trwa analiza dokumentu...";
    analyzeButton.disabled = true;

    const formData = new FormData();
    formData.append("questions", questionsInput.value);
    if (sourceMode === "file") {
        formData.append("file", fileInput.files[0]);
    } else {
        formData.append("document_text", documentInput.value);
    }

    try {
        const response = await fetch("/analyze", {
            method: "POST",
            body: formData
        });

        const data = await readJsonResponse(response);
        if (!response.ok) {
            throw new Error(data.detail || "Analiza nie powiodła się.");
        }
        stopLoadingSequence();
        hideLoadingView();
        renderAnalysisResult(data.result);
        analysisStatus.innerText = "Analiza zakończona.";
        newAnalysisButton.classList.remove("hidden");

    } catch (error) {
        stopLoadingSequence();
        hideLoadingView();
        result.classList.add("hidden");
        analysisForm.classList.remove("collapsed");
        analysisStatus.classList.add("hidden");
        newAnalysisButton.classList.add("hidden");
        analyzeError.innerText = error.message || "Wystąpił błąd podczas komunikacji z API.";
        console.error(error);
    } finally {
        analyzeButton.disabled = false;
    }
}

function startNewAnalysis() {
    stopLoadingSequence();
    hideLoadingView();
    document.getElementById("analysisForm").classList.remove("collapsed");
    document.getElementById("result").classList.add("hidden");
    document.getElementById("resultText").replaceChildren();
    document.getElementById("resultCount").innerText = "";
    document.getElementById("newAnalysisButton").classList.add("hidden");
    document.getElementById("analysisStatus").innerText = "";
    document.getElementById("analysisStatus").classList.add("hidden");
    document.getElementById("analyzeError").innerText = "";
    document.getElementById("questions").value = "";
    document.getElementById("transcriptionError").innerText = "";
    document.getElementById("transcriptionStatus").innerText = "";
    document.getElementById("transcriptionStatus").classList.add("hidden");
    updateSourceFields();
    document.getElementById("questions").focus();
}

async function requestTranscript(formData) {
    const response = await fetch("/transcribe", {
        method: "POST",
        body: formData
    });
    const data = await readJsonResponse(response);
    if (!response.ok) {
        throw new Error(data.detail || "Transkrypcja nie powiodła się.");
    }
    if (typeof data.transcript !== "string") {
        throw new Error("Serwer nie zwrócił tekstowej transkrypcji.");
    }
    return data.transcript;
}

async function transcribeMedia() {
    const fileInput = document.getElementById("mediaFile");
    const youtubeInput = document.getElementById("youtubeUrl");
    const button = document.getElementById("transcribeButton");
    const error = document.getElementById("transcriptionError");
    const status = document.getElementById("transcriptionStatus");
    const file = fileInput.files[0];
    const youtubeUrl = youtubeInput.value.trim();

    error.innerText = "";
    if (Boolean(file) === Boolean(youtubeUrl)) {
        error.innerText = "Wybierz plik albo podaj link YouTube (tylko jedno źródło).";
        return;
    }
    if (file && !/\.(mp4|mp3)$/i.test(file.name)) {
        error.innerText = "Wybierz plik MP4 lub MP3.";
        return;
    }
    if (file && file.size > 500 * 1024 * 1024) {
        error.innerText = "Plik przekracza limit 500 MB.";
        return;
    }

    const formData = new FormData();
    if (file) {
        formData.append("file", file);
    } else {
        formData.append("youtube_url", youtubeUrl);
    }

    button.disabled = true;
    status.classList.add("transcription-loading");
    status.classList.remove("hidden");
    status.innerText = "Trwa transkrypcja nagrania...";

    try {
        document.getElementById("document").value = await requestTranscript(formData);
        document.querySelector('input[name="sourceMode"][value="text"]').checked = true;
        status.innerText = "Transkrypcja gotowa — tekst wstawiono do pola treści.";
        status.classList.remove("transcription-loading");
        const analysisStatus = document.getElementById("analysisStatus");
        analysisStatus.innerText = "Transkrypcja gotowa. Wpisz pytania do tekstu nagrania.";
        updateSourceFields();
        document.getElementById("questions").focus();
    } catch (requestError) {
        status.classList.add("hidden");
        status.classList.remove("transcription-loading");
        error.innerText = requestError.message || "Wystąpił błąd podczas komunikacji z API.";
        console.error(requestError);
    } finally {
        button.disabled = false;
    }
}

function renderAnalysisResult(result) {
    const resultText = document.getElementById("resultText");
    const resultCount = document.getElementById("resultCount");
    resultText.replaceChildren();

    let response = result;
    while (Array.isArray(response) && response.length === 1) {
        response = response[0];
    }

    let answers;
    if (response && Array.isArray(response.answers)) {
        answers = response.answers;
    } else if (
        Array.isArray(response)
        && response.every((item) => item && typeof item === "object")
    ) {
        answers = response;
    }

    if (!answers) {
        resultText.innerText = JSON.stringify(result, null, 2);
        resultCount.innerText = "1";
        return;
    }

    resultCount.innerText = String(answers.length);
    if (!answers.length) {
        resultText.innerText = "Model nie wygenerował odpowiedzi. Spróbuj ponownie.";
        return;
    }

    answers.forEach((item) => {
        const answer = document.createElement("article");
        const question = document.createElement("h3");
        const response = document.createElement("p");
        question.innerText = item.question || "Pytanie";
        response.innerText = typeof item.answer === "string" && item.answer.trim()
            ? item.answer
            : "Model nie wygenerował odpowiedzi. Spróbuj ponownie lub przeformułuj pytanie.";
        answer.append(question, response);
        resultText.append(answer);
    });
}
