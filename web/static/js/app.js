/**
 * GAUS Web UI — Frontend Logic
 *
 * Handles operation triggering, SSE log streaming, job status polling,
 * and production environment confirmation dialogs.
 */

// ---------------------------------------------------------------------------
// State
// ---------------------------------------------------------------------------

/** @type {EventSource|null} */
let activeEventSource = null;

/** @type {number|null} */
let statusPollingInterval = null;

/** @type {string|null} */
let activeJobId = null;

/** @type {string|null} */
let activeEnvironment = null;

/**
 * The currently selected environment for operations.
 * No environment is active by default — user must click a selector button.
 * @type {string|null}
 */
let selectedEnvironment = null;

/** Pending production action callback */
let pendingProdAction = null;

// ---------------------------------------------------------------------------
// Button Status Indicators
// ---------------------------------------------------------------------------

/**
 * Update the status indicator dot on a button.
 *
 * @param {string} environment - The environment name (matches data-env)
 * @param {string} operation - The operation key (matches data-op)
 * @param {string} status - One of: "running", "completed", "failed", or "" to reset
 */
function updateButtonStatus(environment, operation, status) {
    const dot = document.querySelector(
        '.btn-status-dot[data-env="' + environment + '"][data-op="' + operation + '"]'
    );
    if (!dot) return;

    // Set the data-status attribute so CSS handles the color/animation
    if (status) {
        dot.setAttribute("data-status", status);
    } else {
        dot.removeAttribute("data-status");
    }
}

// ---------------------------------------------------------------------------
// Operations
// ---------------------------------------------------------------------------

/** Operations that must show a green (completed) dot before Upgrade is allowed */
const UPGRADE_PREREQUISITES = ["push-file", "status", "pre-check", "backup"];

/**
 * Check whether all prerequisite operations have completed for an environment.
 * Returns an array of human-readable names for any that are NOT yet completed.
 *
 * @param {string} environment - The environment name
 * @returns {string[]} Missing prerequisite labels (empty = all satisfied)
 */
function getMissingUpgradePrerequisites(environment) {
    const labelMap = {
        "push-file": "Upload Upgrade File",
        "status":    "EC2 Status",
        "pre-check": "Pre-Check",
        "backup":    "AWS Backup",
    };

    const missing = [];
    for (const op of UPGRADE_PREREQUISITES) {
        const dot = document.querySelector(
            '.btn-status-dot[data-env="' + environment + '"][data-op="' + op + '"]'
        );
        if (!dot || dot.getAttribute("data-status") !== "completed") {
            missing.push(labelMap[op] || op);
        }
    }
    return missing;
}

/**
 * Trigger a GAUS operation for the given environment.
 *
 * Upgrade is gated behind prerequisite completion (upload, EC2 status,
 * pre-check, and AWS backup must all show green).
 * For production upgrade/backup operations, shows a confirmation dialog
 * before proceeding.
 *
 * @param {string} operation - One of: status, pre-check, backup, upgrade
 * @param {string} environment - Target environment name
 * @param {boolean} isProd - Whether this is a production environment
 */
function triggerOperation(operation, environment, isProd) {
    // Gate upgrade behind prerequisite completion
    if (operation === "upgrade") {
        const missing = getMissingUpgradePrerequisites(environment);
        if (missing.length > 0) {
            appendLogLine("WARNING", "--",
                "Cannot start Upgrade — the following must complete first: " + missing.join(", "));
            return;
        }
    }

    // Production confirmation for destructive operations
    if (isProd && (operation === "upgrade" || operation === "backup")) {
        showConfirmModal(operation, environment, function () {
            executeOperation(operation, environment);
        });
        return;
    }

    // Upgrade confirmation for all environments
    if (operation === "upgrade") {
        showUpgradeConfirmModal(environment, function () {
            executeOperation(operation, environment);
        });
        return;
    }

    // Backup confirmation (Slack summary will be sent)
    if (operation === "backup") {
        showBackupConfirmModal(environment, function () {
            executeOperation(operation, environment);
        });
        return;
    }

    executeOperation(operation, environment);
}

/**
 * Execute an operation by POSTing to the API and starting log streaming.
 *
 * @param {string} operation - The operation to run
 * @param {string} environment - The target environment
 */
async function executeOperation(operation, environment) {
    // Stop any existing stream
    stopLogStream();

    // Disable buttons for this environment
    setEnvironmentButtonsDisabled(environment, true);
    updateEnvironmentBadge(environment, "Running");

    // Clear the log panel and show operation header
    const logContent = document.getElementById("log-content");
    logContent.innerHTML = "";
    appendLogLine("INFO", "--", "Starting " + operation + " for " + environment + "...");

    const logTitle = document.getElementById("log-title");
    logTitle.textContent = operation.charAt(0).toUpperCase() + operation.slice(1) + " — " + environment;

    try {
        const response = await fetch("/api/operations/" + operation, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ environment: environment }),
        });

        if (!response.ok) {
            const errorData = await response.json();
            const errorDetail = errorData.detail || "Request failed with status " + response.status;
            appendLogLine("ERROR", "--", errorDetail);
            setEnvironmentButtonsDisabled(environment, false);
            updateEnvironmentBadge(environment, "Error");
            updateButtonStatus(environment, operation, "failed");
            return;
        }

        const data = await response.json();
        activeJobId = data.job_id;
        activeEnvironment = environment;

        document.getElementById("log-job-id").textContent = "Job: " + data.job_id;
        document.getElementById("log-status").textContent = "Streaming...";
        document.getElementById("btn-stop-stream").classList.remove("hidden");

        updateButtonStatus(environment, operation, "running");

        // Start log streaming and status polling
        startLogStream(data.job_id);
        startStatusPolling(data.job_id, environment, operation);

    } catch (networkError) {
        appendLogLine("ERROR", "--", "Network error: " + networkError.message);
        setEnvironmentButtonsDisabled(environment, false);
        updateEnvironmentBadge(environment, "Error");
        updateButtonStatus(environment, operation, "failed");
    }
}

// ---------------------------------------------------------------------------
// File Upload (Push File)
// ---------------------------------------------------------------------------

/**
 * Handle a file selected from the file picker for Push File.
 *
 * Uploads the file via multipart/form-data POST and then streams
 * the job logs as the file is SFTP'd to the remote server.
 *
 * @param {HTMLInputElement} inputElement - The file input element
 * @param {string} environment - Target environment name
 * @param {boolean} isProd - Whether this is a production environment
 */
async function handleFileSelected(inputElement, environment, isProd) {
    var selectedFile = inputElement.files[0];
    if (!selectedFile) return;

    // Reset the input so the same file can be re-selected
    inputElement.value = "";

    // Production confirmation
    if (isProd) {
        showConfirmModal("push-file", environment, function () {
            uploadFile(selectedFile, environment);
        });
        return;
    }

    uploadFile(selectedFile, environment);
}

/**
 * Upload a file to the server and push it to the remote environment.
 *
 * @param {File} file - The file object from the file picker
 * @param {string} environment - Target environment name
 */
async function uploadFile(file, environment) {
    stopLogStream();

    setEnvironmentButtonsDisabled(environment, true);
    updateEnvironmentBadge(environment, "Running");

    var logContent = document.getElementById("log-content");
    logContent.innerHTML = "";
    appendLogLine("INFO", "--", "Uploading " + file.name + " (" + (file.size / (1024 * 1024)).toFixed(1) + " MB)...");

    var logTitle = document.getElementById("log-title");
    logTitle.textContent = "Push File — " + environment;

    var formData = new FormData();
    formData.append("environment", environment);
    formData.append("file", file);

    try {
        var response = await fetch("/api/operations/push-file", {
            method: "POST",
            body: formData,
        });

        if (!response.ok) {
            var errorData = await response.json();
            var errorDetail = errorData.detail || "Upload failed with status " + response.status;
            appendLogLine("ERROR", "--", errorDetail);
            setEnvironmentButtonsDisabled(environment, false);
            updateEnvironmentBadge(environment, "Error");
            updateButtonStatus(environment, "push-file", "failed");
            return;
        }

        var data = await response.json();
        activeJobId = data.job_id;
        activeEnvironment = environment;

        document.getElementById("log-job-id").textContent = "Job: " + data.job_id;
        document.getElementById("log-status").textContent = "Streaming...";
        document.getElementById("btn-stop-stream").classList.remove("hidden");

        updateButtonStatus(environment, "push-file", "running");

        startLogStream(data.job_id);
        startStatusPolling(data.job_id, environment, "push-file");

    } catch (networkError) {
        appendLogLine("ERROR", "--", "Network error: " + networkError.message);
        setEnvironmentButtonsDisabled(environment, false);
        updateEnvironmentBadge(environment, "Error");
        updateButtonStatus(environment, "push-file", "failed");
    }
}

// ---------------------------------------------------------------------------
// Log Streaming (SSE)
// ---------------------------------------------------------------------------

/**
 * Start an SSE connection to stream logs for the given job.
 *
 * @param {string} jobId - The job to stream logs for
 */
function startLogStream(jobId) {
    stopLogStream();

    activeEventSource = new EventSource("/api/logs/stream/" + jobId);

    activeEventSource.onmessage = function (event) {
        try {
            const logEntry = JSON.parse(event.data);
            appendLogLine(logEntry.level, logEntry.timestamp, logEntry.message);
        } catch (parseError) {
            // Ignore malformed events
        }
    };

    activeEventSource.onerror = function () {
        // SSE will auto-reconnect; update indicator
        document.getElementById("log-status").textContent = "Reconnecting...";
    };
}

/**
 * Stop the active SSE log stream.
 */
function stopLogStream() {
    if (activeEventSource) {
        activeEventSource.close();
        activeEventSource = null;
    }
    document.getElementById("btn-stop-stream").classList.add("hidden");
    document.getElementById("log-status").textContent = "";
}

/**
 * Append a formatted log line to the log panel.
 *
 * @param {string} level - Log level (INFO, WARNING, ERROR, etc.)
 * @param {string} timestamp - HH:MM:SS timestamp
 * @param {string} message - The log message text
 */
function appendLogLine(level, timestamp, message) {
    const logContent = document.getElementById("log-content");
    const logPanel = document.getElementById("log-panel");

    // Remove the placeholder if present
    const placeholder = logContent.querySelector("span.text-gray-600");
    if (placeholder) {
        placeholder.remove();
    }

    // Generate a real timestamp for client-side messages
    if (timestamp === "--") {
        var now = new Date();
        timestamp = String(now.getHours()).padStart(2, "0") + ":" +
                    String(now.getMinutes()).padStart(2, "0") + ":" +
                    String(now.getSeconds()).padStart(2, "0");
    }

    const lineElement = document.createElement("div");
    lineElement.className = "log-line";

    const timestampSpan = document.createElement("span");
    timestampSpan.className = "log-timestamp";
    timestampSpan.textContent = "[" + timestamp + "]";

    const levelSpan = document.createElement("span");
    levelSpan.className = "log-level-" + level;
    levelSpan.textContent = " [" + level + "] ";

    const messageSpan = document.createElement("span");
    messageSpan.className = "log-message";
    messageSpan.textContent = message;

    lineElement.appendChild(timestampSpan);
    lineElement.appendChild(levelSpan);
    lineElement.appendChild(messageSpan);

    logContent.appendChild(lineElement);

    // Auto-scroll to bottom
    logPanel.scrollTop = logPanel.scrollHeight;
}

/**
 * Clear all log lines from the panel.
 */
function clearLogs() {
    const logContent = document.getElementById("log-content");
    logContent.innerHTML = '<span class="text-gray-600">Waiting for operation...</span>';
    document.getElementById("log-job-id").textContent = "";
    document.getElementById("log-title").textContent = "Log Output";
}

// ---------------------------------------------------------------------------
// Status Polling
// ---------------------------------------------------------------------------

/**
 * Start polling the job status endpoint every 3 seconds.
 *
 * Updates the environment badge and stops polling + streaming when
 * the job reaches a terminal state (completed or failed).
 *
 * @param {string} jobId - The job to poll
 * @param {string} environment - The environment to update badges for
 * @param {string} operation - The operation key for button status updates
 */
function startStatusPolling(jobId, environment, operation) {
    stopStatusPolling();

    statusPollingInterval = setInterval(async function () {
        try {
            const response = await fetch("/api/status/" + jobId);
            if (!response.ok) return;

            const job = await response.json();

            if (job.status === "completed") {
                handleJobComplete(environment, job, operation);
            } else if (job.status === "failed") {
                handleJobFailed(environment, job, operation);
            }
        } catch (pollError) {
            // Silently ignore polling errors
        }
    }, 3000);
}

/**
 * Stop the status polling interval.
 */
function stopStatusPolling() {
    if (statusPollingInterval) {
        clearInterval(statusPollingInterval);
        statusPollingInterval = null;
    }
}

/**
 * Handle a job that completed successfully.
 *
 * @param {string} environment - The environment name
 * @param {object} job - The job status data
 * @param {string} operation - The operation key for button status updates
 */
function handleJobComplete(environment, job, operation) {
    stopStatusPolling();
    // Keep the log stream open briefly to capture final messages
    setTimeout(function () { stopLogStream(); }, 2000);

    setEnvironmentButtonsDisabled(environment, false);
    updateEnvironmentBadge(environment, "Ready");
    document.getElementById("log-status").textContent = "Completed";

    if (operation) {
        updateButtonStatus(environment, operation, "completed");

        // Pre-checks validate upgrade file and GA status, so mark those
        // prerequisites as satisfied when pre-check passes
        if (operation === "pre-check") {
            updateButtonStatus(environment, "push-file", "completed");
            updateButtonStatus(environment, "status", "completed");
        }
    }

    appendLogLine("INFO", "--", "");
    appendLogLine("INFO", "--", "=== Job completed successfully ===");

    updateJobsTable(job);
}

/**
 * Handle a job that failed.
 *
 * @param {string} environment - The environment name
 * @param {object} job - The job status data
 * @param {string} operation - The operation key for button status updates
 */
function handleJobFailed(environment, job, operation) {
    stopStatusPolling();
    setTimeout(function () { stopLogStream(); }, 2000);

    setEnvironmentButtonsDisabled(environment, false);
    updateEnvironmentBadge(environment, "Failed");
    document.getElementById("log-status").textContent = "Failed";

    if (operation) {
        updateButtonStatus(environment, operation, "failed");
    }

    appendLogLine("ERROR", "--", "");
    appendLogLine("ERROR", "--", "=== Job failed: " + (job.error || "Unknown error") + " ===");

    updateJobsTable(job);

    // Reset badge to Ready after a brief display
    setTimeout(function () {
        updateEnvironmentBadge(environment, "Ready");
    }, 10000);
}

// ---------------------------------------------------------------------------
// UI Helpers
// ---------------------------------------------------------------------------

/**
 * Select an environment and enable its operation buttons.
 * The other environment's buttons are disabled.
 *
 * @param {string} envName - The environment name to activate
 */
function selectEnvironment(envName) {
    if (selectedEnvironment === envName) return;

    // Block switching while a job is running
    if (activeJobId && statusPollingInterval) {
        appendLogLine("WARNING", "--", "Cannot switch environment while an operation is running");
        return;
    }

    selectedEnvironment = envName;

    // Update all environment cards and their buttons
    document.querySelectorAll('.env-card').forEach(function (card) {
        var cardEnv = card.getAttribute('data-env');
        var isSelected = (cardEnv === envName);

        // Toggle card active styling
        card.classList.toggle('env-active', isSelected);

        // Enable/disable operation buttons within this card
        card.querySelectorAll('.btn-action').forEach(function (btn) {
            btn.disabled = !isSelected;
        });
    });

    // Update selector button active indicators and stop attention pulse
    document.querySelectorAll('.env-selector-btn').forEach(function (btn) {
        btn.classList.remove('needs-attention');
        var btnEnv = btn.getAttribute('data-env-selector');
        if (btnEnv === envName) {
            btn.setAttribute('data-active', 'true');
        } else {
            btn.removeAttribute('data-active');
        }
    });

    appendLogLine("INFO", "--", "Environment selected: " + envName.toUpperCase());
}

/**
 * Enable or disable all action buttons for an environment.
 *
 * @param {string} environment - The environment name
 * @param {boolean} disabled - Whether to disable the buttons
 */
function setEnvironmentButtonsDisabled(environment, disabled) {
    var buttons = document.querySelectorAll('button.btn-action[data-env="' + environment + '"]');
    buttons.forEach(function (button) {
        if (disabled) {
            button.disabled = true;
        } else {
            // Only re-enable buttons if this environment is currently selected
            button.disabled = (selectedEnvironment !== environment);
        }
    });
}

/**
 * Update the status badge for an environment card.
 *
 * @param {string} environment - The environment name
 * @param {string} status - Display text for the badge (Ready, Running, Failed, Error)
 */
function updateEnvironmentBadge(environment, status) {
    const badge = document.querySelector('.env-status-badge[data-env="' + environment + '"]');
    if (!badge) return;

    badge.textContent = status;

    // Reset classes
    badge.className = "env-status-badge px-2.5 py-1 text-xs font-medium rounded-full";

    switch (status) {
        case "Running":
            badge.classList.add("bg-yellow-900/50", "text-yellow-400", "border", "border-yellow-800", "status-running");
            break;
        case "Ready":
            badge.classList.add("bg-green-900/50", "text-green-400", "border", "border-green-800");
            break;
        case "Failed":
        case "Error":
            badge.classList.add("bg-red-900/50", "text-red-400", "border", "border-red-800");
            break;
        default:
            badge.classList.add("bg-gray-900/50", "text-gray-400", "border", "border-gray-800");
    }
}

/**
 * Add or update a job row in the recent jobs table.
 *
 * @param {object} job - The job status data
 */
function updateJobsTable(job) {
    const tableBody = document.getElementById("jobs-table-body");
    if (!tableBody) return;

    // Remove the "No jobs yet" placeholder if present
    const placeholder = tableBody.querySelector("td[colspan]");
    if (placeholder) {
        placeholder.closest("tr").remove();
    }

    // Check if this job already has a row
    let existingRow = tableBody.querySelector('tr[data-job-id="' + job.job_id + '"]');

    const displayTime = job.started_at || job.created_at || "";

    function createStatusBadge(status) {
        const badge = document.createElement("span");
        badge.className = "job-status-badge";
        badge.setAttribute("data-status", status);
        badge.textContent = status;
        return badge;
    }

    if (existingRow) {
        existingRow.cells[3].textContent = "";
        existingRow.cells[3].appendChild(createStatusBadge(job.status));
    } else {
        const newRow = document.createElement("tr");
        newRow.setAttribute("data-job-id", job.job_id);
        newRow.className = "border-b border-gray-700/50 hover:bg-gray-750/50 cursor-pointer";
        newRow.onclick = function () {
            loadJobLogs(job.job_id, job.operation, job.environment);
        };

        var cells = [
            { cls: "px-4 py-2 font-mono text-xs text-blue-400 hover:text-blue-300", text: job.job_id },
            { cls: "px-4 py-2 text-gray-300", text: job.operation },
            { cls: "px-4 py-2 text-gray-300", text: job.environment },
            { cls: "px-4 py-2", node: createStatusBadge(job.status) },
            { cls: "px-4 py-2 text-xs text-gray-500", text: displayTime },
        ];
        for (var i = 0; i < cells.length; i++) {
            var td = document.createElement("td");
            td.className = cells[i].cls;
            if (cells[i].node) {
                td.appendChild(cells[i].node);
            } else {
                td.textContent = cells[i].text;
            }
            newRow.appendChild(td);
        }

        tableBody.insertBefore(newRow, tableBody.firstChild);
    }
}

// ---------------------------------------------------------------------------
// Load Stored Job Logs
// ---------------------------------------------------------------------------

/**
 * Fetch and display stored log entries for a previous job.
 *
 * @param {string} jobId - The job ID to load logs for
 * @param {string} operation - The operation name (for the header)
 * @param {string} environment - The environment name (for the header)
 */
async function loadJobLogs(jobId, operation, environment) {
    // Stop any active live stream
    stopLogStream();
    stopStatusPolling();

    // Update header
    var logTitle = document.getElementById("log-title");
    logTitle.textContent = operation.charAt(0).toUpperCase() + operation.slice(1) + " - " + environment;
    document.getElementById("log-job-id").textContent = "Job: " + jobId;
    document.getElementById("log-status").textContent = "Loading...";

    // Clear the log panel
    var logContent = document.getElementById("log-content");
    logContent.innerHTML = "";

    try {
        var response = await fetch("/api/logs/" + jobId);
        if (!response.ok) {
            appendLogLine("ERROR", "--", "Failed to load logs (HTTP " + response.status + ")");
            document.getElementById("log-status").textContent = "Error";
            return;
        }

        var data = await response.json();
        var logEntries = data.log_entries || [];

        if (logEntries.length === 0) {
            appendLogLine("INFO", "--", "No stored log entries for this job.");
            document.getElementById("log-status").textContent = "No logs";
            return;
        }

        for (var i = 0; i < logEntries.length; i++) {
            appendLogLine(logEntries[i].level, logEntries[i].timestamp, logEntries[i].message);
        }

        document.getElementById("log-status").textContent =
            data.status + " — " + logEntries.length + " lines";

        // Highlight the clicked row
        highlightJobRow(jobId);

    } catch (networkError) {
        appendLogLine("ERROR", "--", "Network error: " + networkError.message);
        document.getElementById("log-status").textContent = "Error";
    }
}

/**
 * Highlight the selected job row in the table.
 *
 * @param {string} jobId - The job ID of the row to highlight
 */
function highlightJobRow(jobId) {
    // Remove highlight from all rows
    var allRows = document.querySelectorAll("#jobs-table-body tr");
    allRows.forEach(function (row) {
        row.classList.remove("bg-gray-700/30");
    });

    // Add highlight to the selected row
    var selectedRow = document.querySelector('tr[data-job-id="' + jobId + '"]');
    if (selectedRow) {
        selectedRow.classList.add("bg-gray-700/30");
    }
}

// ---------------------------------------------------------------------------
// Production Confirmation Modal
// ---------------------------------------------------------------------------

/**
 * Show the production confirmation modal.
 *
 * @param {string} operation - The operation being confirmed
 * @param {string} environment - The target environment
 * @param {function} onConfirm - Callback to execute if confirmed
 */
function showConfirmModal(operation, environment, onConfirm) {
    pendingProdAction = onConfirm;

    const modal = document.getElementById("confirm-modal");
    const message = document.getElementById("confirm-message");
    const input = document.getElementById("confirm-input");

    message.textContent =
        "You are about to run " + operation.toUpperCase() +
        " on the PRODUCTION environment. This is a potentially destructive operation.";

    input.value = "";
    modal.classList.add("active");
    input.focus();
}

/**
 * Close the confirmation modal without proceeding.
 */
function closeConfirmModal() {
    const modal = document.getElementById("confirm-modal");
    modal.classList.remove("active");
    pendingProdAction = null;
}

/**
 * Validate the confirmation input and execute the pending action.
 */
function confirmProdAction() {
    const input = document.getElementById("confirm-input");
    if (input.value.trim() !== "prod") {
        input.classList.add("border-red-500");
        input.focus();
        return;
    }

    var action = pendingProdAction;
    closeConfirmModal();

    if (action) {
        action();
    }
}

// ---------------------------------------------------------------------------
// Upgrade Confirmation Modal
// ---------------------------------------------------------------------------

/** Pending upgrade action callback */
var pendingUpgradeAction = null;

/**
 * Show the upgrade confirmation modal.
 *
 * @param {string} environment - The target environment
 * @param {function} onConfirm - Callback to execute if confirmed
 */
function showUpgradeConfirmModal(environment, onConfirm) {
    pendingUpgradeAction = onConfirm;

    var modal = document.getElementById("upgrade-confirm-modal");
    var message = document.getElementById("upgrade-confirm-message");

    message.textContent =
        "You are about to start the upgrade process for " +
        environment.toUpperCase() + ". This will stop GoAnywhere, apply the upgrade, and restart the service. Please confirm.";

    modal.classList.add("active");
}

/**
 * Close the upgrade confirmation modal without proceeding.
 */
function closeUpgradeConfirmModal() {
    var modal = document.getElementById("upgrade-confirm-modal");
    modal.classList.remove("active");
    pendingUpgradeAction = null;
}

/**
 * Execute the pending upgrade action.
 */
function proceedUpgrade() {
    var action = pendingUpgradeAction;
    closeUpgradeConfirmModal();
    if (action) {
        action();
    }
}

// ---------------------------------------------------------------------------
// Backup Confirmation Modal
// ---------------------------------------------------------------------------

/** Pending backup action callback */
var pendingBackupAction = null;

/** Environment for the pending backup action */
var pendingBackupEnvironment = null;

/**
 * Show the backup confirmation modal.
 *
 * @param {string} environment - The target environment
 * @param {function} onConfirm - Callback to execute if confirmed
 */
function showBackupConfirmModal(environment, onConfirm) {
    pendingBackupAction = onConfirm;
    pendingBackupEnvironment = environment;

    var modal = document.getElementById("backup-confirm-modal");
    var message = document.getElementById("backup-confirm-message");

    message.textContent =
        "You are about to create AWS backups (AMI, EBS, RDS) for " +
        environment.toUpperCase() + ".";

    modal.classList.add("active");
}

/**
 * Close the backup confirmation modal without proceeding.
 */
function closeBackupConfirmModal() {
    var modal = document.getElementById("backup-confirm-modal");
    modal.classList.remove("active");
    pendingBackupAction = null;
    pendingBackupEnvironment = null;
}

/**
 * Execute the pending backup action.
 */
function proceedBackup() {
    var action = pendingBackupAction;
    closeBackupConfirmModal();
    if (action) {
        action();
    }
}

/**
 * Skip backup and mark it as completed so upgrade prerequisites are satisfied.
 */
function skipBackup() {
    var environment = pendingBackupEnvironment;
    closeBackupConfirmModal();
    if (environment) {
        updateButtonStatus(environment, "backup", "completed");
        appendLogLine("WARNING", "--", "AWS Backup SKIPPED by user for " + environment.toUpperCase());
    }
}

// Allow pressing Enter in the confirmation input
document.addEventListener("DOMContentLoaded", function () {
    // No environment selected by default — disable all operation buttons
    document.querySelectorAll('.btn-action').forEach(function (btn) {
        btn.disabled = true;
    });

    const confirmInput = document.getElementById("confirm-input");
    if (confirmInput) {
        confirmInput.addEventListener("keydown", function (event) {
            if (event.key === "Enter") {
                confirmProdAction();
            } else if (event.key === "Escape") {
                closeConfirmModal();
            }
        });
    }

    // Escape key closes any open confirmation modal
    document.addEventListener("keydown", function (event) {
        if (event.key === "Escape") {
            closeUpgradeConfirmModal();
            closeBackupConfirmModal();
        }
    });
});
