/*
 * Server-Sent Events over POST.
 *
 * EventSource can only send GET requests, which cannot carry the CSRF header.
 * This returns an object with the parts of the EventSource interface that the
 * troubleshoot pages use: onmessage, onerror, addEventListener() and close().
 */
function openPostEventStream(url, params) {
    var controller = new AbortController();
    var listeners = {};
    var closed = false;

    var stream = {
        onmessage: null,
        onerror: null,
        addEventListener: function(type, handler) { listeners[type] = handler; },
        close: function() { closed = true; controller.abort(); }
    };

    var eventType = 'message';
    var dataLines = [];
    var pending = '';

    function dispatch(type, data) {
        var handler = type === 'message' ? stream.onmessage : listeners[type];
        if (!closed && handler) { handler({ data: data }); }
    }

    function consume(line) {
        if (line === '') {
            if (dataLines.length > 0) { dispatch(eventType, dataLines.join('\n')); }
            eventType = 'message';
            dataLines = [];
        } else if (line.indexOf('event:') === 0) {
            eventType = line.slice(6).trim();
        } else if (line.indexOf('data:') === 0) {
            dataLines.push(line.slice(5).replace(/^ /, ''));
        }
    }

    function read(reader, decoder) {
        return reader.read().then(function(result) {
            if (result.done) { return; }
            var lines = (pending + decoder.decode(result.value, { stream: true })).split(/\r\n|\r|\n/);
            pending = lines.pop();
            lines.forEach(consume);
            return read(reader, decoder);
        });
    }

    fetch(url, {
        method: 'POST',
        body: params,
        credentials: 'same-origin',
        headers: { 'X-CSRFToken': document.querySelector('meta[name="csrf-token"]').content },
        signal: controller.signal
    }).then(function(response) {
        var contentType = response.headers.get('Content-Type') || '';
        if (!response.ok || contentType.indexOf('text/event-stream') !== 0) {
            dispatch('message', 'ERROR: Request rejected (HTTP ' + response.status +
                                '). Reload the page and try again.');
            return;
        }
        return read(response.body.getReader(), new TextDecoder());
    }).catch(function() {
        // Network failure or abort: reported through onerror below.
    }).then(function() {
        // Like EventSource, report the end of a stream the caller did not close.
        if (!closed && stream.onerror) { stream.onerror(); }
    });

    return stream;
}
