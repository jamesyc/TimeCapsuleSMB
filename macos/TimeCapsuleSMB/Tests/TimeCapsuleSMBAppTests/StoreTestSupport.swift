import Foundation
import XCTest
@testable import TimeCapsuleSMBApp

// Fixture setup uses the same construction and persistence primitives as the app.
// Existing profiles are chosen explicitly by the caller; this helper owns no matching policy.
@MainActor
extension DeviceRegistryStore {
    @discardableResult
    func storeTestProfile(
        configuredDevice: ConfiguredDeviceState,
        discoveredDevice: DiscoveredDevice?,
        passwordState: DevicePasswordState,
        preferredID: DeviceProfile.ID = UUID().uuidString.lowercased(),
        existingProfileID: DeviceProfile.ID? = nil
    ) async throws -> DeviceProfile {
        let profile = try await makeConfiguredDeviceProfile(
            configuredDevice: configuredDevice,
            discoveredDevice: discoveredDevice,
            passwordState: passwordState,
            preferredID: preferredID,
            existingProfileID: existingProfileID
        )
        return try await saveProfile(profile)
    }
}

final class InMemoryPasswordStore: PasswordStore {
    enum Failure: Error {
        case read
        case save
        case delete
    }

    var readFailure: Failure?
    var saveFailure: Failure?
    var deleteFailure: Failure?
    private(set) var passwordReadCount = 0
    private(set) var availabilityReadCount = 0
    /// Saved items that, like a keychain item needing approval, a read would prompt for.
    var requiresAuthentication = false

    private var passwords: [String: String]
    private var invalidAccounts: Set<String>

    init(passwords: [String: String] = [:], invalidAccounts: Set<String> = []) {
        self.passwords = passwords
        self.invalidAccounts = invalidAccounts
    }

    func password(for account: String) throws -> String {
        passwordReadCount += 1
        if readFailure != nil {
            throw PasswordStoreError.unavailable("In-memory password store read failed.")
        }
        guard let password = passwords[account] else {
            throw PasswordStoreError.missing
        }
        return password
    }

    func save(_ password: String, for account: String) throws {
        if saveFailure != nil {
            throw PasswordStoreError.unavailable("In-memory password store save failed.")
        }
        passwords[account] = password
        invalidAccounts.remove(account)
    }

    func deletePassword(for account: String) throws {
        if deleteFailure != nil {
            throw PasswordStoreError.unavailable("In-memory password store delete failed.")
        }
        passwords.removeValue(forKey: account)
        invalidAccounts.remove(account)
    }

    func markInvalid(account: String) {
        invalidAccounts.insert(account)
    }

    func credentialAvailability(for account: String) -> CredentialAvailability {
        availabilityReadCount += 1
        if readFailure != nil {
            return .unavailable("In-memory password store read failed.")
        }
        if passwords[account] == nil {
            return .missing
        }
        return requiresAuthentication ? .authenticationRequired : .available
    }

    func resetTracking() {
        passwordReadCount = 0
        availabilityReadCount = 0
    }

    func state(for account: String) -> DevicePasswordState {
        if readFailure != nil {
            return .keychainUnavailable
        }
        if invalidAccounts.contains(account) {
            return .invalid
        }
        return passwords[account] == nil ? .missing : .available
    }
}

private func writeConfigArtifactIfNeeded(
    operation: String,
    context: DeviceRuntimeContext?,
    events: [BackendEvent]
) {
    guard let context,
          ["configure", "update-config-settings"].contains(operation),
          events.contains(where: { $0.operation == operation && $0.type == "result" && $0.ok == true }) else {
        return
    }
    try? FileManager.default.createDirectory(at: context.configURL.deletingLastPathComponent(), withIntermediateDirectories: true)
    if operation == "configure" {
        try? "TC_HOST=root@10.0.0.2\nTC_SSH_OPTS=\n".write(
            to: context.configURL,
            atomically: true,
            encoding: .utf8
        )
    } else {
        let existing = (try? String(contentsOf: context.configURL, encoding: .utf8)) ?? "TC_HOST=root@10.0.0.2\n"
        try? (existing + "TC_TEST_SETTINGS_SYNCED=1\n").write(
            to: context.configURL,
            atomically: true,
            encoding: .utf8
        )
    }
}

final class StoreTestRunner: HelperRunning, @unchecked Sendable {
    struct Call: Equatable, Sendable {
        let helperPath: String?
        let operation: String
        let params: [String: JSONValue]
        let context: DeviceRuntimeContext?
    }

    struct Response: Sendable {
        let events: [BackendEvent]
        let result: HelperRunResult
        let delayNanoseconds: UInt64
        let pauseBeforeEvents: Bool
        let pauseAfterEvents: Bool

        init(
            events: [BackendEvent],
            result: HelperRunResult = HelperRunResult(exitCode: 0, sawTerminalEvent: true, stderr: ""),
            delayNanoseconds: UInt64 = 0,
            pauseBeforeEvents: Bool = false,
            pauseAfterEvents: Bool = false
        ) {
            self.events = events
            self.result = result
            self.delayNanoseconds = delayNanoseconds
            self.pauseBeforeEvents = pauseBeforeEvents
            self.pauseAfterEvents = pauseAfterEvents
        }
    }

    private let queue = DispatchQueue(label: "TimeCapsuleSMBAppTests.StoreTestRunner")
    private var storedResponses: [Response]
    private var storedCalls: [Call] = []

    init(responses: [Response]) {
        self.storedResponses = responses
    }

    var calls: [Call] {
        queue.sync { storedCalls }
    }

    func run(
        helperPath: String?,
        operation: String,
        params: [String: JSONValue],
        requestID: String,
        context: DeviceRuntimeContext?,
        onEvent: @escaping @Sendable (BackendEvent) async -> Void
    ) async -> HelperRunResult {
        let response = queue.sync {
            storedCalls.append(Call(helperPath: helperPath, operation: operation, params: params, context: context))
            if storedResponses.isEmpty {
                if operation == "update-config-settings" {
                    return Response(events: [BackendEvent(
                        requestId: requestID,
                        type: "result",
                        operation: operation,
                        ok: true,
                        payload: .object([
                            "summary": .string("Device profile settings synchronized."),
                            "summary_key": .string("settings_synchronized"),
                            "summary_args": .array([])
                        ])
                    )])
                }
                return Response(
                    events: [BackendEvent.error(
                        operation: operation,
                        code: "missing_test_response",
                        message: "No test response queued.",
                        requestId: requestID
                    )],
                    result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: "")
                )
            }
            return storedResponses.removeFirst()
        }
        writeConfigArtifactIfNeeded(operation: operation, context: context, events: response.events)

        if response.delayNanoseconds > 0 {
            try? await Task.sleep(nanoseconds: response.delayNanoseconds)
        }
        if Task.isCancelled {
            await onEvent(BackendEvent.error(
                operation: operation,
                code: "cancelled",
                message: L10n.string("helper.error.cancelled"),
                requestId: requestID
            ))
            return HelperRunResult(exitCode: 130, sawTerminalEvent: true, stderr: "")
        }
        for event in response.events {
            await onEvent(event.withRequestId(requestID))
        }
        return response.result
    }
}

/// Answers the Local Network preflight only when a test says so.
final class GatedLocalNetworkPreflightChecker: LocalNetworkPreflightChecking, @unchecked Sendable {
    private let lock = NSLock()
    private var count = 0
    var checkCount: Int { lock.lock(); defer { lock.unlock() }; return count }
    private var continuation: CheckedContinuation<LocalNetworkPreflightResult, Never>?
    var isWaiting: Bool {
        lock.lock(); defer { lock.unlock() }
        return continuation != nil
    }
    func check() async -> LocalNetworkPreflightResult {
        await withCheckedContinuation { next in
            lock.lock(); count += 1; continuation = next; lock.unlock()
        }
    }
    func finish(_ status: LocalNetworkPreflightStatus) {
        lock.lock(); let next = continuation; continuation = nil; lock.unlock()
        next?.resume(returning: LocalNetworkPreflightResult(status: status, detail: nil,
                      durationMilliseconds: 7, serviceType: "_airport._tcp"))
    }
}

final class FixedLocalNetworkPreflightChecker: LocalNetworkPreflightChecking {
    private let result: LocalNetworkPreflightResult
    private(set) var checkCount = 0

    init(status: LocalNetworkPreflightStatus, detail: String? = nil) {
        self.result = LocalNetworkPreflightResult(
            status: status,
            detail: detail,
            durationMilliseconds: 7,
            serviceType: "_airport._tcp"
        )
    }

    func check() async -> LocalNetworkPreflightResult {
        checkCount += 1
        return result
    }
}

final class TestRecordingURLOpener: URLOpening {
    private(set) var openedURLs: [URL] = []

    func open(_ url: URL) {
        openedURLs.append(url)
    }
}

extension PausingStoreTestRunner {
    /// A helper that answers each run with the next of `responses`, results
    /// kept. A run `before` picks waits before its events; one `after` picks
    /// sends its events, then waits before it exits.
    static func pausing(
        _ responses: [StoreTestRunner.Response],
        before: (Int) -> Bool = { _ in false },
        after: (Int) -> Bool = { _ in false }
    ) -> PausingStoreTestRunner {
        PausingStoreTestRunner(responses: responses.enumerated().map { index, response in
            .init(
                events: response.events, result: response.result, delayNanoseconds: response.delayNanoseconds,
                pauseBeforeEvents: before(index), pauseAfterEvents: after(index)
            )
        })
    }
}

final class PausingStoreTestRunner: HelperRunning, @unchecked Sendable {
    typealias Call = StoreTestRunner.Call
    typealias Response = StoreTestRunner.Response

    private let queue = DispatchQueue(label: "TimeCapsuleSMBAppTests.PausingStoreTestRunner")
    private let pauseGate = PauseGate()
    private var storedResponses: [Response]
    private var storedCalls: [Call] = []

    init(responses: [Response]) {
        self.storedResponses = responses
    }

    var calls: [Call] {
        queue.sync { storedCalls }
    }

    func finishAll() {
        pauseGate.resumeAll()
    }

    func run(
        helperPath: String?,
        operation: String,
        params: [String: JSONValue],
        requestID: String,
        context: DeviceRuntimeContext?,
        onEvent: @escaping @Sendable (BackendEvent) async -> Void
    ) async -> HelperRunResult {
        let response = queue.sync {
            storedCalls.append(Call(helperPath: helperPath, operation: operation, params: params, context: context))
            if storedResponses.isEmpty {
                if operation == "update-config-settings" {
                    return Response(events: [BackendEvent(
                        requestId: requestID,
                        type: "result",
                        operation: operation,
                        ok: true,
                        payload: .object([
                            "summary": .string("Device profile settings synchronized."),
                            "summary_key": .string("settings_synchronized"),
                            "summary_args": .array([])
                        ])
                    )])
                }
                return Response(
                    events: [BackendEvent.error(
                        operation: operation,
                        code: "missing_test_response",
                        message: "No pausing test response queued.",
                        requestId: requestID
                    )],
                    result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: "")
                )
            }
            return storedResponses.removeFirst()
        }
        writeConfigArtifactIfNeeded(operation: operation, context: context, events: response.events)

        if response.pauseBeforeEvents {
            await pauseGate.wait()
        }
        if Task.isCancelled {
            await onEvent(BackendEvent.error(
                operation: operation,
                code: "cancelled",
                message: L10n.string("helper.error.cancelled"),
                requestId: requestID
            ))
            return HelperRunResult(exitCode: 130, sawTerminalEvent: true, stderr: "")
        }
        for event in response.events {
            await onEvent(event.withRequestId(requestID))
        }
        if response.pauseAfterEvents {
            await pauseGate.wait()
        }
        if Task.isCancelled {
            await onEvent(BackendEvent.error(
                operation: operation,
                code: "cancelled",
                message: L10n.string("helper.error.cancelled"),
                requestId: requestID
            ))
            return HelperRunResult(exitCode: 130, sawTerminalEvent: true, stderr: "")
        }
        return response.result
    }
}

final class PauseGate: @unchecked Sendable {
    private let lock = NSLock()
    private var continuations: [UUID: CheckedContinuation<Void, Never>] = [:]
    private var isOpen = false

    var waitingCount: Int {
        lock.lock()
        defer { lock.unlock() }
        return continuations.count
    }

    func wait() async {
        let id = UUID()
        await withTaskCancellationHandler {
            await withCheckedContinuation { continuation in
                lock.lock()
                // Cancellation can arrive before the continuation is registered.
                if isOpen || Task.isCancelled {
                    lock.unlock()
                    continuation.resume()
                    return
                }
                continuations[id] = continuation
                lock.unlock()
            }
        } onCancel: {
            resume(id)
        }
    }

    func resumeAll() {
        lock.lock()
        isOpen = true
        let pending = Array(continuations.values)
        continuations.removeAll()
        lock.unlock()
        pending.forEach { $0.resume() }
    }

    private func resume(_ id: UUID) {
        lock.lock()
        let continuation = continuations.removeValue(forKey: id)
        lock.unlock()
        continuation?.resume()
    }
}

final class OperationKeyedStoreTestRunner: HelperRunning, @unchecked Sendable {
    struct Key: Hashable, Sendable {
        let operation: String
        let profileID: String?

        init(_ operation: String, profileID: String? = nil) {
            self.operation = operation
            self.profileID = profileID
        }
    }

    typealias Call = StoreTestRunner.Call
    typealias Response = StoreTestRunner.Response

    private let queue = DispatchQueue(label: "TimeCapsuleSMBAppTests.OperationKeyedStoreTestRunner")
    private var storedResponses: [Key: [Response]]
    private var storedCalls: [Call] = []
    private var pauseGates: [Key: PauseGate] = [:]
    private var eventSinks: [String: @Sendable (BackendEvent) async -> Void] = [:]

    init(responses: [Key: [Response]]) {
        self.storedResponses = responses
    }

    var calls: [Call] {
        queue.sync { storedCalls }
    }

    func finishAll() {
        let gates = queue.sync { Array(pauseGates.values) }
        gates.forEach { $0.resumeAll() }
    }

    func finish(_ key: Key) {
        let gate = queue.sync { pauseGates[key] }
        gate?.resumeAll()
    }

    // Deliver through the real BackendClient callback without rewriting the
    // event's identity, so tests can exercise stale and legacy helper output.
    func send(_ event: BackendEvent, to requestID: String) async {
        let sink = queue.sync { eventSinks[requestID] }
        guard let sink else {
            XCTFail("No active helper callback for request \(requestID)")
            return
        }
        await sink(event)
    }

    func run(
        helperPath: String?,
        operation: String,
        params: [String: JSONValue],
        requestID: String,
        context: DeviceRuntimeContext?,
        onEvent: @escaping @Sendable (BackendEvent) async -> Void
    ) async -> HelperRunResult {
        let (response, pauseGate) = queue.sync {
            eventSinks[requestID] = onEvent
            storedCalls.append(Call(helperPath: helperPath, operation: operation, params: params, context: context))
            let key = Key(operation, profileID: context?.profileID)
            if var responses = storedResponses[key], !responses.isEmpty {
                let response = responses.removeFirst()
                storedResponses[key] = responses
                let pauseGate = pauseGates[key] ?? PauseGate()
                pauseGates[key] = pauseGate
                return (response, pauseGate)
            }
            let fallbackKey = Key(operation)
            if var responses = storedResponses[fallbackKey], !responses.isEmpty {
                let response = responses.removeFirst()
                storedResponses[fallbackKey] = responses
                let pauseGate = pauseGates[fallbackKey] ?? PauseGate()
                pauseGates[fallbackKey] = pauseGate
                return (response, pauseGate)
            }
            let pauseGate = pauseGates[key] ?? PauseGate()
            pauseGates[key] = pauseGate
            return (Response(
                events: [BackendEvent.error(
                    operation: operation,
                    code: "missing_test_response",
                    message: "No keyed test response queued.",
                    requestId: requestID
                )],
                result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: "")
            ), pauseGate)
        }
        defer { queue.sync { eventSinks[requestID] = nil } }
        writeConfigArtifactIfNeeded(operation: operation, context: context, events: response.events)

        if response.delayNanoseconds > 0 {
            try? await Task.sleep(nanoseconds: response.delayNanoseconds)
        }
        if response.pauseBeforeEvents {
            await pauseGate.wait()
        }
        if Task.isCancelled {
            await onEvent(BackendEvent.error(
                operation: operation,
                code: "cancelled",
                message: L10n.string("helper.error.cancelled"),
                requestId: requestID
            ))
            return HelperRunResult(exitCode: 130, sawTerminalEvent: true, stderr: "")
        }
        for event in response.events {
            await onEvent(event.withRequestId(requestID))
        }
        if response.pauseAfterEvents {
            await pauseGate.wait()
        }
        return response.result
    }
}

/// Returns once the main-actor updates the stores' subscriptions have queued
/// so far have run. It assumes Swift runs main-actor tasks as main-queue jobs
/// in the order they were queued, as its main executor does today, and checks
/// that with a task of its own: if that changes, it fails instead of returning
/// before the updates it waits for.
@MainActor
func runQueuedStoreUpdates(file: StaticString = #filePath, line: UInt = #line) async {
    let earlierTask = QueuedTaskProbe()
    Task { @MainActor in earlierTask.ran = true }
    await withCheckedContinuation { continuation in
        DispatchQueue.main.async { continuation.resume() }
    }
    XCTAssertTrue(earlierTask.ran, "A main-actor task queued earlier has not run yet", file: file, line: line)
}

@MainActor
private final class QueuedTaskProbe {
    var ran = false
}

/// The timeout only guards against a hang, so it is generous: CI runs these
/// tests with --parallel on a few cores, where a store's next step can wait
/// seconds for the main actor. A passing test never waits for it.
@MainActor
func waitUntilStoreState(
    timeoutNanoseconds: UInt64 = 20_000_000_000,
    _ condition: @escaping @MainActor () -> Bool
) async throws {
    let start = DispatchTime.now().uptimeNanoseconds
    while !condition() {
        if DispatchTime.now().uptimeNanoseconds - start > timeoutNanoseconds {
            XCTFail("Timed out waiting for store state change.")
            return
        }
        try await Task.sleep(nanoseconds: 10_000_000)
    }
}

/// An error as the helper sends it: with the guidance its code has, under
/// app/recovery.py's localization key for it.
func helperError(operation: String, code: String, message: String, localizationKey: String? = nil) throws -> BackendErrorViewModel {
    let recovery = try recoveryValue(title: code, actions: [], localizationKey: localizationKey ?? code)
        .decode(BackendRecoveryPayload.self)
    return BackendErrorViewModel(operation: operation, code: code, message: message, recovery: recovery)
}

func recoveryValue(
    title: String,
    actions: [String],
    suggestedOperation: String = "doctor",
    actionIDs: [String] = [],
    message: String? = nil,
    localizationKey: String? = nil,
    localizationValues: [String: String] = [:],
    localNetworkBlock: String? = nil
) -> JSONValue {
    var values: [String: JSONValue] = [
        "title": .string(title),
        "message": .string(message ?? title),
        "actions": .array(actions.map(JSONValue.string)),
        "action_ids": .array(actionIDs.map(JSONValue.string)),
        "retryable": .bool(true),
        "suggested_operation": .string(suggestedOperation)
    ]
    if let localizationKey {
        values["localization_key"] = .string(localizationKey)
    }
    if !localizationValues.isEmpty {
        values["localization_values"] = .object(localizationValues.mapValues(JSONValue.string))
    }
    if let localNetworkBlock {
        values["local_network_block"] = .string(localNetworkBlock)
    }
    return .object(values)
}

func testDeviceRecord(
    name: String = "Office Capsule",
    hostname: String = "office-capsule.local.",
    ipv4: [String] = ["10.0.0.2"],
    ipv6: [String] = [],
    syap: String = "119",
    model: String = "Time Capsule",
    fullname: String = "Office Capsule._airport._tcp.local.",
    serviceType: String = "_airport._tcp.local.",
    services: [String] = ["_airport._tcp.local."],
    airportMAC: String? = nil
) -> JSONValue {
    var properties: [String: JSONValue] = ["syAP": .string(syap), "model": .string(model)]
    if let airportMAC { properties["waMA"] = .string(airportMAC) }
    return .object([
        "name": .string(name),
        "hostname": .string(hostname),
        "service_type": .string(serviceType),
        "port": .number(5009),
        "ipv4": .array(ipv4.map(JSONValue.string)),
        "ipv6": .array(ipv6.map(JSONValue.string)),
        "services": .array(services.map(JSONValue.string)),
        "properties": .object(properties),
        "fullname": .string(fullname)
    ])
}

/// An AirPort Express as discovery reports it: a model the helper's table rejects.
func testExpressDevice() -> JSONValue {
    testDiscoveredDevice(
        id: "bonjour:express",
        name: "Living Room Express",
        host: "10.0.0.40",
        hostname: "express.local.",
        syap: "115",
        model: "AirPort10,115",
        supportedModel: false,
        fullname: "Living Room Express._airport._tcp.local."
    )
}

func testDiscoveredDevice(
    id: String = "bonjour:office-capsule._airport._tcp.local",
    name: String = "Office Capsule",
    host: String = "10.0.0.2",
    hostname: String = "office-capsule.local.",
    addresses: [String]? = nil,
    ipv4: [String]? = nil,
    ipv6: [String] = [],
    sshHost: String? = nil,
    syap: String? = "119",
    model: String? = "Time Capsule",
    supportedModel: Bool? = nil,
    fullname: String = "Office Capsule._airport._tcp.local.",
    selectedRecord: JSONValue? = nil
) -> JSONValue {
    let hostIsIPv6 = host.contains(":")
    let resolvedIPv4 = ipv4 ?? (hostIsIPv6 ? [] : [host])
    let resolvedIPv6 = ipv6.isEmpty && hostIsIPv6 ? [host] : ipv6
    let lanIPv4 = resolvedIPv4.first { !$0.hasPrefix("169.254.") }
    let resolvedAddresses = addresses ?? (resolvedIPv4 + resolvedIPv6)
    let resolvedSSHHost = sshHost ?? ((lanIPv4 != nil || !resolvedIPv6.isEmpty) ? "root@\(host)" : nil)
    let record = selectedRecord ?? testDeviceRecord(
        name: name,
        hostname: hostname,
        ipv4: resolvedIPv4,
        ipv6: resolvedIPv6,
        syap: syap ?? "",
        model: model ?? "",
        fullname: fullname
    )
    var payload: [String: JSONValue] = [
        "id": .string(id),
        "name": .string(name),
        "host": .string(host),
        "ssh_host": resolvedSSHHost.map(JSONValue.string) ?? .null,
        "hostname": .string(hostname),
        "addresses": .array(resolvedAddresses.map(JSONValue.string)),
        "ipv4": .array(resolvedIPv4.map(JSONValue.string)),
        "ipv6": .array(resolvedIPv6.map(JSONValue.string)),
        "syap": syap.map(JSONValue.string) ?? .null,
        "model": model.map(JSONValue.string) ?? .null,
        "service_type": .string("_airport._tcp.local."),
        "fullname": .string(fullname),
        "selected_record": record
    ]
    // Older helpers send no supported_model; leave it out unless a test sets it.
    if let supportedModel {
        payload["supported_model"] = .bool(supportedModel)
    }
    return .object(payload)
}

/// A result payload carrying only a summary, keyed the way the helper sends it.
func testSummaryPayload(_ text: String, key: String, args: [JSONValue] = []) -> JSONValue {
    .object([
        "summary": .string(text),
        "summary_key": .string(key),
        "summary_args": .array(args)
    ])
}

func testDiscoverPayload(records: [JSONValue], devices: [JSONValue]? = nil) -> JSONValue {
    let deviceValues: [JSONValue]
    if let devices {
        deviceValues = devices
    } else {
        deviceValues = records.map { record -> JSONValue in
            let name = record.stringValue(for: "name") ?? "Office Capsule"
            let hostname = record.stringValue(for: "hostname") ?? "office-capsule.local."
            let fullname = record.stringValue(for: "fullname") ?? "\(name)._airport._tcp.local."
            let ipv4 = testStringArray(record, for: "ipv4")
            let ipv6 = testStringArray(record, for: "ipv6")
            let preferredIPv4 = ipv4.first { !$0.hasPrefix("169.254.") }
            let host = preferredIPv4 ?? ipv6.first ?? hostname
            let sshHost = preferredIPv4 != nil || !ipv6.isEmpty ? "root@\(host)" : nil
            return testDiscoveredDevice(
                id: "bonjour:\(fullname.lowercased())",
                name: name,
                host: host,
                hostname: hostname,
                addresses: ipv4 + ipv6,
                ipv4: ipv4,
                ipv6: ipv6,
                sshHost: sshHost,
                fullname: fullname,
                selectedRecord: record
            )
        }
    }
    return .object([
        "schema_version": .number(1),
        "instances": .array([]),
        "resolved": .array(records),
        "devices": .array(deviceValues),
        "counts": .object([
            "instances": .number(0),
            "resolved": .number(Double(records.count)),
            "devices": .number(Double(deviceValues.count))
        ]),
        "summary": .string("Discovered \(deviceValues.count) \(deviceValues.count == 1 ? "device" : "devices")."),
        "summary_key": .string("discovered_devices"),
        "summary_args": .array([.number(Double(deviceValues.count))])
    ])
}

func testStringArray(_ value: JSONValue, for key: String) -> [String] {
    guard case .object(let object) = value,
          case .array(let values)? = object[key] else {
        return []
    }
    return values.compactMap { item in
        guard case .string(let string) = item else {
            return nil
        }
        return string
    }
}

extension DiscoveredDevice {
    init(record: BonjourResolvedServicePayload, index: Int) {
        let stableParts = [
            record.fullname,
            record.serviceType,
            record.name,
            record.hostname,
            record.ipv4.joined(separator: ","),
            record.ipv6.joined(separator: ",")
        ]
        let stableID = stableParts
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
            .joined(separator: "|")

        let resolvedName = record.name.isEmpty ? (record.hostname.isEmpty ? "AirPort Device" : record.hostname) : record.name
        let addresses = Self.testNetworkAddresses(ipv4: record.ipv4, ipv6: record.ipv6)
        let identity = DeviceNetworkIdentity(
            configuredSSHTarget: "",
            hostname: record.hostname,
            bonjourName: resolvedName,
            bonjourFullname: record.fullname,
            addresses: addresses
        )

        let connectionTarget = identity.preferredSetupTarget
        self.init(
            id: stableID.isEmpty ? "discovered-\(index)" : stableID,
            name: resolvedName,
            connectionTarget: connectionTarget,
            sshHost: DeviceEndpointPolicy.rootSSHTarget(connectionTarget),
            hostname: record.hostname,
            networkAddresses: identity.addresses,
            syap: Self.testNonEmpty(record.properties["syAP"] ?? record.properties["syap"]),
            model: Self.testNonEmpty(record.properties["model"] ?? record.properties["am"]),
            rawRecord: record.jsonValue,
            airportMAC: record.properties["waMA"]
        )
    }

    private static func testNetworkAddresses(ipv4: [String], ipv6: [String]) -> [DeviceNetworkAddress] {
        var addresses = ipv4.compactMap { DeviceNetworkAddress(value: $0, source: .bonjour) }
        addresses += ipv6.compactMap { DeviceNetworkAddress(value: $0, source: .bonjour) }
        return DeviceEndpointPolicy.uniqueAddresses(addresses)
    }

    private static func testNonEmpty(_ value: String?) -> String? {
        guard let trimmed = value?.trimmingCharacters(in: .whitespacesAndNewlines), !trimmed.isEmpty else {
            return nil
        }
        return trimmed
    }
}

/// configure's answer that it set up the AirPort at `host`.
func testConfigureResponse(
    host: String = "10.0.0.2",
    airportMAC: String? = nil,
    pauseBeforeEvents: Bool = false
) -> StoreTestRunner.Response {
    StoreTestRunner.Response(
        events: [BackendEvent(type: "result", operation: "configure", ok: true,
                              payload: testConfigurePayload(host: host, airportMAC: airportMAC))],
        pauseBeforeEvents: pauseBeforeEvents
    )
}

/// discover's answer listing these Bonjour records.
func testDiscoverResponse(_ records: [JSONValue] = [], devices: [JSONValue]? = nil) -> StoreTestRunner.Response {
    StoreTestRunner.Response(events: [
        BackendEvent(type: "result", operation: "discover", ok: true, payload: testDiscoverPayload(records: records, devices: devices))
    ])
}

/// Configure's answer for an AirPort the app has saved: it stopped before
/// writing a config. With `pauseAfterEvents` its helper has not exited yet, as
/// while it sends telemetry. `foundHost`: where a typed device name led.
func testSavedAirportStopResponse(
    airportMAC: String, foundHost: String? = nil, pauseAfterEvents: Bool = false
) -> StoreTestRunner.Response {
    var details: [String: JSONValue] = ["airport_mac": .string(airportMAC)]
    if let foundHost {
        details["host"] = .string(foundHost)
    }
    return StoreTestRunner.Response(events: [
        BackendEvent(type: "error", operation: "configure", code: "device_already_saved",
                     message: "This AirPort is already saved.", details: .object(details))
    ], result: HelperRunResult(exitCode: 1, sawTerminalEvent: true, stderr: ""), pauseAfterEvents: pauseAfterEvents)
}

func testConfigurePayload(
    host: String = "10.0.0.2",
    configPath: String = "/tmp/profile/.env",
    syap: String = "119",
    model: String = "Time Capsule",
    payloadFamily: String = "netbsd6_samba4",
    deviceGeneration: String = "tc_gen4",
    airportMAC: String? = nil
) -> JSONValue {
    .object([
        "schema_version": .number(1),
        "config_path": .string(configPath),
        "host": .string(host),
        "configure_id": .string("cfg-1"),
        "ssh_authenticated": .bool(true),
        "device_syap": .string(syap),
        "device_model": .string(model),
        "airport_mac": airportMAC.map(JSONValue.string) ?? .null,
        "compatibility": .object([
            "os_name": .string("NetBSD"),
            "os_release": .string("6.0"),
            "arch": .string("powerpc"),
            "elf_endianness": .string("big"),
            "payload_family": .string(payloadFamily),
            "device_generation": .string(deviceGeneration),
            "supported": .bool(true),
            "syap_candidates": .array([.string(syap)]),
            "model_candidates": .array([.string(model)])
        ]),
        "device": .object([
            "host": .string(host),
            "syap": .string(syap),
            "model": .string(model)
        ]),
        "summary": .string("Configuration saved and SSH authentication verified."),
        "summary_key": .string("configuration_saved"),
        "summary_args": .array([])
    ])
}

func testConfiguredDevice(
    host: String = "10.0.0.2",
    configPath: String = "/tmp/profile/.env",
    syap: String = "119",
    model: String = "Time Capsule",
    payloadFamily: String = "netbsd6_samba4",
    deviceGeneration: String = "tc_gen4",
    airportMAC: String? = nil
) throws -> ConfiguredDeviceState {
    ConfiguredDeviceState(payload: try testConfigurePayload(
        host: host,
        configPath: configPath,
        syap: syap,
        model: model,
        payloadFamily: payloadFamily,
        deviceGeneration: deviceGeneration,
        airportMAC: airportMAC
    ).decode(ConfigurePayload.self))
}

func testNetBSD4Profile() throws -> DeviceProfile {
    DeviceProfile.make(
        id: "device-one",
        configuredDevice: try testConfiguredDevice(payloadFamily: "netbsd4_samba4"),
        discoveredDevice: nil,
        applicationSupportURL: URL(fileURLWithPath: "/tmp/timecapsulesmb-tests", isDirectory: true)
    )
}

/// A doctor result as the helper sends it, with the counts, each section's
/// status and the overall status that services/doctor.py's doctor_report
/// works out for these checks.
func testDoctorPayload(fatal: Bool = false, checks: [JSONValue]) -> JSONValue {
    func counts(_ checks: [JSONValue]) -> [String: Int] {
        Dictionary(uniqueKeysWithValues: ["PASS", "WARN", "FAIL", "INFO"].map { status in
            (status, checks.filter { $0.stringValue(for: "status") == status }.count)
        })
    }
    func details(_ check: JSONValue) -> JSONValue? {
        guard case .object(let fields) = check else { return nil }
        return fields["details"]
    }
    func json(_ counts: [String: Int]) -> JSONValue {
        .object(counts.mapValues { .number(Double($0)) })
    }
    var sections: [String: JSONValue] = [:]
    var statuses: [String] = []
    for (name, domain) in [("computer", DoctorCheckDomain.thisMac), ("device", .device)] {
        let own = checks.filter { DoctorCheckDomainPolicy.domain(for: details($0)?.stringValue(for: "domain")) == domain }
        let ownCounts = counts(own)
        let checked = domain == .thisMac || own.contains { details($0)?.stringValue(for: "code") != "device_not_checked" }
        let status = ownCounts["FAIL"]! > 0 ? "fail" : ownCounts["WARN"]! > 0 ? "warn" : checked ? "pass" : "not_checked"
        statuses.append(status)
        sections[name] = .object(["status": .string(status), "counts": json(ownCounts)])
    }
    let overall = statuses.contains("fail") ? "fail" : statuses.contains("warn") ? "warn" : "pass"
    return .object([
        "schema_version": .number(1),
        "fatal": .bool(fatal),
        "results": .array(checks),
        "counts": json(counts(checks)),
        "status": .string(overall),
        "sections": .object(sections),
        "error": fatal ? .string("doctor failed") : .null,
        "summary": .string(fatal ? "Doctor found one or more fatal problems." : "Doctor checks passed."),
        "summary_key": .string(fatal ? "doctor_found_fatal" : "doctor_checks_passed"),
        "summary_args": .array([])
    ])
}

func testDoctorCheck(
    status: String,
    message: String,
    domain: String,
    code: String? = nil,
    extraDetails: [String: JSONValue] = [:]
) -> JSONValue {
    var details: [String: JSONValue] = extraDetails
    details["domain"] = .string(domain)
    if let code {
        details["code"] = .string(code)
    }
    return .object([
        "status": .string(status),
        "message": .string(message),
        "details": .object(details)
    ])
}

func testReachabilityPayload(
    status: String = "reachable",
    summary: String = "SSH reachable; SMB port reachable.",
    summaryKey: String = "reachability.all_reachable",
    installState: String? = nil,
    installedReleaseTag: String? = nil,
    installedVersionCode: Int? = nil,
    appReleaseTag: String? = nil
) -> JSONValue {
    guard case .object(var payload) = testReachabilityPayloadWithoutVersion(
        status: status, summary: summary, summaryKey: summaryKey
    ) else { return .null }
    // Left out unless given, as an older helper's payload does.
    if let installState { payload["install_state"] = .string(installState) }
    if let installedReleaseTag { payload["installed_release_tag"] = .string(installedReleaseTag) }
    if let installedVersionCode { payload["installed_version_code"] = .number(Double(installedVersionCode)) }
    if let appReleaseTag { payload["app_release_tag"] = .string(appReleaseTag) }
    return .object(payload)
}

private func testReachabilityPayloadWithoutVersion(
    status: String,
    summary: String,
    summaryKey: String
) -> JSONValue {
    .object([
        "schema_version": .number(1),
        "status": .string(status),
        "ssh_host": .string("root@10.0.0.2"),
        "smb_host": .string("10.0.0.2"),
        "checks": .array([
            .object([
                "id": .string("ssh_port"),
                "status": .string(status == "unreachable" ? "FAIL" : "PASS"),
                "message": .string("SSH port checked."),
                "host": .string("10.0.0.2")
            ]),
            .object([
                "id": .string("smb_port"),
                "status": .string(status == "reachable" ? "PASS" : "FAIL"),
                "message": .string("SMB port checked."),
                "host": .string("10.0.0.2")
            ])
        ]),
        "counts": .object([
            "PASS": .number(status == "reachable" ? 2 : (status == "partial" ? 1 : 0)),
            "FAIL": .number(status == "reachable" ? 0 : (status == "partial" ? 1 : 2))
        ]),
        "summary": .string(summary),
        "summary_key": .string(summaryKey),
        "summary_args": .array([])
    ])
}

func testSSHAccessPayload(
    host: String = "10.0.0.2",
    acpPortReachable: Bool = true,
    sshPortReachable: Bool = false,
    summary: String = "AirPort ACP is reachable, but SSH is closed.",
    summaryKey: String = "ssh.acp_reachable_ssh_closed"
) -> JSONValue {
    .object([
        "schema_version": .number(1),
        "host": .string(host),
        "acp_port_reachable": .bool(acpPortReachable),
        "ssh_port_reachable": .bool(sshPortReachable),
        "acp_port_error": acpPortReachable ? .null : .string("ACP port is closed."),
        "ssh_port_error": sshPortReachable ? .null : .string("SSH port is closed."),
        "ssh_disabled_likely": .bool(acpPortReachable && !sshPortReachable),
        "summary": .string(summary),
        "summary_key": .string(summaryKey),
        "summary_args": .array([])
    ])
}

func testDeployResultPayload(
    payloadFamily: String = "netbsd6_samba4",
    verified: Bool = true,
    netbsd4: Bool = false
) -> JSONValue {
    .object([
        "schema_version": .number(1),
        "payload_dir": .string("/Volumes/dk2/.samba4"),
        "netbsd4": .bool(netbsd4),
        "payload_family": .string(payloadFamily),
        "requires_reboot": .bool(true),
        "rebooted": .bool(true),
        "reboot_requested": .bool(true),
        "waited": .bool(true),
        "verified": .bool(verified),
        "message": .string("Install completed."),
        "summary": .string("Deployment completed."),
        "summary_key": .string("deploy_completed"),
        "summary_args": .array([])
    ])
}

func testDeployState(
    status: DeviceDeployStateStatus = .succeeded,
    startedAt: Date = Date(timeIntervalSince1970: 120),
    updatedAt: Date = Date(timeIntervalSince1970: 120),
    finishedAt: Date? = Date(timeIntervalSince1970: 120),
    stage: String? = nil,
    payloadFamily: String? = "netbsd6_samba4",
    rebootRequested: Bool? = true,
    verified: Bool? = true,
    summary: String = "installed",
    errorCode: String? = nil,
    errorMessage: String? = nil,
    recovery: DeviceRecoverySnapshot? = nil,
    diagnosticText: String? = nil
) -> DeviceDeployStateSnapshot {
    DeviceDeployStateSnapshot(
        operationID: nil,
        startedAt: startedAt,
        updatedAt: updatedAt,
        finishedAt: finishedAt,
        status: status,
        stage: stage,
        payloadFamily: payloadFamily,
        rebootRequested: rebootRequested,
        verified: verified,
        summary: summary,
        errorCode: errorCode,
        errorMessage: errorMessage,
        recovery: recovery,
        diagnosticText: diagnosticText
    )
}

func testRuntimeState(
    state: DeviceRuntimeState = .installedVerified,
    source: DeviceRuntimeEvidenceSource = .deploy,
    stage: String? = nil,
    payloadFamily: String? = "netbsd6_samba4",
    verified: Bool? = true,
    summary: String = "installed",
    errorCode: String? = nil,
    errorMessage: String? = nil,
    recovery: DeviceRecoverySnapshot? = nil
) -> DeviceRuntimeStateSnapshot {
    DeviceRuntimeStateSnapshot(
        state: state,
        source: source,
        stage: stage,
        payloadFamily: payloadFamily,
        verified: verified,
        summary: summary,
        errorCode: errorCode,
        errorMessage: errorMessage,
        recovery: recovery
    )
}

func testActivationResultPayload(alreadyActive: Bool) -> JSONValue {
    .object([
        "schema_version": .number(1),
        "already_active": .bool(alreadyActive),
        "summary": .string(alreadyActive ? "NetBSD 4 payload was already active." : "NetBSD 4 activation completed."),
        "summary_key": .string(alreadyActive ? "activation_already_active" : "activation_completed"),
        "summary_args": .array([])
    ])
}

func testUninstallResultPayload(waited: Bool, verified: Bool) -> JSONValue {
    .object([
        "schema_version": .number(1),
        "summary": .string(verified ? "Uninstall completed." : "Uninstall completed without post-reboot verification."),
        "summary_key": .string(verified ? "uninstall_completed" : "uninstall_unverified"),
        "summary_args": .array([]),
        "requires_reboot": .bool(true),
        "rebooted": .bool(false),
        "reboot_requested": .bool(true),
        "waited": .bool(waited),
        "verified": .bool(verified)
    ])
}

func testFsckListPayload(targets: [JSONValue]) -> JSONValue {
    .object([
        "schema_version": .number(1),
        "targets": .array(targets),
        "counts": .object(["targets": .number(Double(targets.count))]),
        "summary": .string("Found \(targets.count) HFS \(targets.count == 1 ? "volume" : "volumes")."),
        "summary_key": .string("hfs_volumes_found"),
        "summary_args": .array([.number(Double(targets.count))])
    ])
}

func testFsckTargetPayload(
    name: String?,
    device: String = "/dev/dk2",
    mountpoint: String = "/Volumes/dk2",
    builtin: Bool = true,
    mounted: Bool = true
) -> JSONValue {
    var payload: [String: JSONValue] = [
        "device": .string(device),
        "mountpoint": .string(mountpoint),
        "builtin": .bool(builtin),
        "mounted": .bool(mounted)
    ]
    if let name {
        payload["name"] = .string(name)
    }
    return .object(payload)
}

func testFsckPlanPayload(
    target: JSONValue? = nil,
    device: String = "/dev/dk2",
    mountpoint: String = "/Volumes/dk2"
) -> JSONValue {
    .object([
        "schema_version": .number(1),
        "target": target ?? testFsckTargetPayload(name: "Data"),
        "device": .string(device),
        "mountpoint": .string(mountpoint),
        "reboot_required": .bool(true),
        "wait_after_reboot": .bool(false),
        "summary": .string("Dry-run plan generated for fsck."),
        "summary_key": .string("fsck_plan_generated"),
        "summary_args": .array([])
    ])
}

func testFsckResultPayload(returncode: Int) -> JSONValue {
    .object([
        "schema_version": .number(1),
        "device": .string("/dev/dk2"),
        "mountpoint": .string("/Volumes/dk2"),
        "returncode": .number(Double(returncode)),
        "reboot_requested": .bool(false),
        "waited": .bool(false),
        "verified": .bool(false),
        "summary": .string("Disk repair completed with fsck."),
        "summary_key": .string("fsck_completed"),
        "summary_args": .array([])
    ])
}

/// The shape of `fsck_result_payload(error=...)`: a failed repair keeps the
/// device fields, and its summary is the failure text.
func testFsckFailedResultPayload(returncode: Int) -> JSONValue {
    let failure = "fsck_hfs exited with status \(returncode); the disk may still need repair."
    return .object([
        "schema_version": .number(1),
        "device": .string("/dev/dk2"),
        "mountpoint": .string("/Volumes/dk2"),
        "returncode": .number(Double(returncode)),
        "reboot_requested": .bool(true),
        "waited": .bool(true),
        "verified": .bool(true),
        "error": .string(failure),
        "summary": .string(failure),
        "summary_key": .string("fsck_failed"),
        "summary_args": .array([.number(Double(returncode))])
    ])
}

/// How tests read the maintenance stores as one. The app reads each workflow
/// on its own.
@MainActor
extension MaintenanceStore {
    /// On the app's own lanes, as stores built without a device are.
    convenience init(backend: BackendClient) {
        self.init(coordinator: OperationCoordinator(backend: backend))
    }

    convenience init(coordinator: OperationCoordinator) {
        self.init(coordinator: coordinator, laneKey: .app)
    }

    var isRunning: Bool {
        MaintenanceWorkflow.allCases.contains { isRunning(for: $0) }
    }

    /// The selected workflow's error, else the first workflow's that has one.
    var error: BackendErrorViewModel? {
        error(for: selectedWorkflow) ?? MaintenanceWorkflow.allCases.lazy.compactMap { self.error(for: $0) }.first
    }

    var currentStage: OperationStageState? {
        currentStage(for: selectedWorkflow) ?? MaintenanceWorkflow.allCases.lazy.compactMap { self.currentStage(for: $0) }.first
    }
}

@MainActor
extension OperationCoordinator {
    /// The confirmation `operation` waits for on whichever lane ran it, also
    /// while its helper is still exiting, before the app may answer it.
    func pendingConfirmation(for operation: String) -> PendingConfirmation? {
        allLanes.lazy.compactMap(\.backend.pendingConfirmation).first { $0.operation == operation }
    }
}

/// The helper's request to confirm `operation` before it goes on; a
/// `presentationID` names the app's own text for it.
func testConfirmationRequired(operation: String, id: String, presentationID: String? = nil) -> BackendEvent {
    var details: [String: JSONValue] = [
        "title": .string("Confirm \(operation)"),
        "message": .string("Confirm \(operation)."),
        "action_title": .string("Confirm"),
        "confirmation_id": .string(id)
    ]
    if let presentationID {
        details["presentation_id"] = .string(presentationID)
        details["presentation_values"] = .object(["host": .string("10.0.0.2")])
    }
    return BackendEvent(
        type: "error", operation: operation, code: "confirmation_required",
        message: "Confirm \(operation).", details: .object(details)
    )
}
