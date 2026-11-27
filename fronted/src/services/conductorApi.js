const API_BASE_URL =
  import.meta.env.VITE_API_BASE_URL || '';

function errorMessage(data, fallback) {
  return data?.error?.message || data?.error || data?.message || fallback;
}

export async function getConductorDashboard(matatuId) {
  const url = matatuId
    ? `${API_BASE_URL}/api/conductor/dashboard/${matatuId}`
    : `${API_BASE_URL}/api/conductor/dashboard`;
  const response = await fetch(url, {
    method: 'GET',
    credentials: 'include',
    headers: {
      Accept: 'application/json',
    },
  });

  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(errorMessage(data, `Dashboard request failed: ${response.status}`));
  }

  return response.json();
}

export async function getDestinationChangeRequests(matatuId) {
  const url = matatuId
    ? `${API_BASE_URL}/api/conductor/destination-change-requests/${matatuId}`
    : `${API_BASE_URL}/api/conductor/destination-change-requests`;
  const response = await fetch(url, {
    method: 'GET',
    credentials: 'include',
    headers: {
      Accept: 'application/json',
    },
  });
  const data = await response.json().catch(() => ({}));

  if (!response.ok) {
    throw new Error(errorMessage(data, `Could not load requests: ${response.status}`));
  }

  return data.requests || [];
}

export async function decideDestinationChangeRequest(requestId, action, csrfToken) {
  if (!csrfToken) {
    throw new Error('Your session has expired. Please log in again.');
  }

  const response = await fetch(
    `${API_BASE_URL}/api/conductor/destination-change-requests/${requestId}/decision`,
    {
      method: 'POST',
      credentials: 'include',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRF-Token': csrfToken,
      },
      body: JSON.stringify({ action }),
    }
  );
  const data = await response.json().catch(() => ({}));

  if (!response.ok) {
    throw new Error(errorMessage(data, `Could not resolve request: ${response.status}`));
  }

  return data;
}

export async function getConductorEmergencyAlerts(matatuId) {
  const url = matatuId
    ? `${API_BASE_URL}/api/conductor/emergency-alerts/${matatuId}`
    : `${API_BASE_URL}/api/conductor/emergency-alerts`;
  const response = await fetch(url, {
    method: 'GET',
    credentials: 'include',
    headers: {
      Accept: 'application/json',
    },
  });
  const data = await response.json().catch(() => ({}));

  if (!response.ok) {
    throw new Error(errorMessage(data, `Could not load emergency alerts: ${response.status}`));
  }

  return data;
}

// The backend derives the vehicle from the authenticated conductor session.
export async function acknowledgeEmergencyAlert(alertId, csrfToken) {
  if (!csrfToken) {
    throw new Error('Your session has expired. Please log in again.');
  }

  const response = await fetch(
    `${API_BASE_URL}/api/conductor/emergency-alerts/${alertId}/acknowledge`,
    {
      method: 'POST',
      credentials: 'include',
      headers: {
        'X-CSRF-Token': csrfToken,
      },
    }
  );
  const data = await response.json().catch(() => ({}));

  if (!response.ok) {
    throw new Error(errorMessage(data, `Could not acknowledge alert: ${response.status}`));
  }

  return data;
}

export async function getConductorQRCode() {
  const response = await fetch(
    `${API_BASE_URL}/api/conductor/qr-code`,
    {
      method: 'GET',
      credentials: 'include',
      headers: {
        Accept: 'application/json',
      },
    }
  );
  const data = await response.json().catch(() => ({}));

  if (!response.ok) {
    throw new Error(errorMessage(data, `Could not generate QR code: ${response.status}`));
  }

  return data;
}