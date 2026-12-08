# Hotel Operations Automation Agent

A Python-based automation agent developed as part of the Azzurro Hotels technical assessment. The application integrates with a hotel management REST API to monitor hotel activity and automate routine operational tasks.

The goal is to reduce manual intervention, respond to guest requests, and coordinate room operations while respecting hotel policies and operational constraints.

## Features

### 1. Automated room allocation
- Monitors guest arrival events.
- Matches room requirements with guest bookings.
- Considers room type and step-free accessibility requirements.
- Prioritises the smallest suitable room to preserve larger rooms.
- Avoids assigning occupied, dirty, or currently cleaned rooms.
- Retries pending allocations when suitable rooms become available.

### 2. Cleaning coordination
- Detects guest check-outs.
- Identifies rooms that require cleaning.
- Coordinates up to two cleaners simultaneously.
- Tracks cleaning activity and completion events.

### 3. Guest message handling
- Monitors incoming guest messages.
- Classifies requests into categories such as:
  - Safety concerns
  - Room maintenance problems
  - Refund requests
  - Noise complaints
  - Early check-in requests
  - Lost property
  - General questions
- Generates contextual responses.
- Escalates safety and refund-related requests to management.
- Avoids sending duplicate replies when the API reports that a message has already been answered.

### 4. Maintenance coordination
- Identifies room maintenance requests.
- Maintains a repair queue.
- Coordinates repairs based on the availability of one repair person.
- Processes repair completion events.

### 5. Live event monitoring
- Polls the hotel API for new events.
- Uses event sequence numbers and the API-provided cursor to track progress.
- Refreshes room and booking information.
- Handles temporary API failures with retry logic.
- Logs operational activity and errors.

### 6. Manual operator controls
The application also provides a command-line interface for manual intervention.

Available commands:

| Command | Purpose |
|---|---|
| `help` | Display available commands |
| `status` | Refresh and display hotel status |
| `assign BOOKING_ID ROOM` | Manually assign a room |
| `clean ROOM` | Start cleaning |
| `repair ROOM` | Start a repair |
| `reply MESSAGE_ID \| TEXT \| TOPICS \| true/false` | Send a manual guest reply |

Unexpected operational notices are displayed in the terminal so that a human operator can review and take action.

## Technology Stack

- **Language:** Python
- **HTTP Integration:** Requests
- **API Architecture:** REST API
- **Data Handling:** JSON
- **Concurrency:** Python threading and queues
- **Logging:** Python logging module
- **Configuration:** Environment variables

## Architecture

The application follows an event-driven polling approach.

1. Connect to the hotel REST API.
2. Retrieve current hotel status.
3. Poll for new events.
4. Identify the event type.
5. Execute the relevant operational workflow.
6. Refresh room and booking information when required.
7. Retry temporary failures and process pending tasks.
8. Record activity in the application log.

## Setup and Installation

### Prerequisites
- Python 3.9 or above
- pip
- Access to the hotel assessment API
- Valid hotel API key

### 1. Clone the repository

```bash
git clone https://github.com/YOUR_USERNAME/hotel-operations-agent.git
cd hotel-operations-agent
```

### 2. Install dependencies

```bash
pip install requests
```

### 3. Configure the API key

For Windows PowerShell:

```powershell
$env:HOTEL_API_KEY = "YOUR_API_KEY"
```

Do not hardcode API keys or commit credentials to the repository.

### 4. Run the application

```powershell
py hotel_agent.py
```

The agent will connect to the hotel API and begin monitoring events.

## Logging

Application activity is recorded in:

```text
hotel_agent.log
```

The log includes:
- Incoming hotel events
- Room assignments
- Cleaning operations
- Guest message classifications and replies
- Maintenance actions
- API errors and retry attempts
- Operational notices

## Design Considerations

- **Operational constraints:** Room allocation respects room capacity, accessibility, and cleanliness.
- **Reliability:** Temporary server failures are handled with retry logic.
- **Duplicate prevention:** Already-replied messages are not answered again.
- **Human oversight:** Unexpected notices are surfaced for operator attention.
- **Resource management:** Cleaning and repair workflows respect available staff capacity.
- **API efficiency:** Requests are rate-limited to remain below the API request limit.

## Future Improvements

Potential enhancements include:

- LLM-based interpretation of previously unseen guest requests.
- AI-assisted intent classification and response generation.
- More advanced room allocation optimisation.
- Improved deadline-aware scheduling for cleaning and maintenance.
- Persistent state recovery after application restarts.
- Automated decision explanations and operational summaries.
- A web-based dashboard for monitoring hotel operations.

## Project Scope

This project was developed as an assessment prototype against the Azzurro Hotels simulation API. It demonstrates REST API integration, event processing, operational automation, exception handling, and workflow coordination.

**Note:** Guest message classification currently uses rule-based keyword matching. The AI/LLM-based interpretation described in Future Improvements is not yet implemented.