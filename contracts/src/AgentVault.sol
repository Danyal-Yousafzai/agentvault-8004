// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {IERC20Minimal} from "./interfaces/IERC20Minimal.sol";
import {IIdentityRegistry, IReputationRegistry} from "./interfaces/IERC8004.sol";
import {IVaultRegistry} from "./interfaces/IVaultRegistry.sol";

/// @title AgentVault
/// @notice Non-custodial USDC vault an owner hands to an AI agent. Spending policy is enforced on-chain, so a
/// hijacked agent (or a stolen agent key) can't spend more than the owner allowed.
/// @dev POLICY FAILURES NEVER REVERT. pay() records the violation, emits PolicyViolation and returns false,
/// so the event and the violation counter persist on-chain. Only access control (onlyAgent) reverts.
/// Agents must send pay() with a manual gas limit: gas estimation is fine, but a too-tight limit can make the
/// try/catch around ERC-8004 calls fall into the fail-closed branch.
contract AgentVault {
    // ------------------------------------------------------------------ errors (non-policy paths only)
    error NotOwner();
    error NotAgent();
    error ZeroAddress();
    error BadLimits();
    error NotPaid();
    error AlreadyRated();
    error BadValue();
    error NoViolation();
    error AlreadyReported();
    error AgentIsFrozen();
    error VaultPaused();
    error TransferFailed();

    // ------------------------------------------------------------------ events
    event Paid(bytes32 indexed challengeId, uint256 indexed merchantId, address payTo, uint256 amount);
    event PolicyViolation(address indexed agent, uint256 indexed merchantId, address payTo, uint256 amount, uint8 reason);
    event AgentFrozen(address indexed agent, uint256 violations);
    event Rated(bytes32 indexed challengeId, uint256 indexed merchantId, int128 value);
    event MerchantReported(uint256 indexed merchantId, uint8 reason);
    event Deposited(address indexed from, uint256 amount);
    event Withdrawn(address indexed to, uint256 amount);
    event LimitsUpdated(uint256 perTxCap, uint256 dailyCap, uint256 newMerchantDailyCap);
    event AgentUpdated(address indexed previousAgent, address indexed newAgent);
    event PausedSet(bool paused);
    event ViolationsReset();

    // ------------------------------------------------------------------ violation reasons
    uint8 public constant REASON_PAUSED = 1;
    uint8 public constant REASON_FROZEN = 2;
    uint8 public constant REASON_ZERO_AMOUNT = 3;
    uint8 public constant REASON_UNREGISTERED_PAYEE = 4;
    uint8 public constant REASON_OVER_TX_CAP = 5;
    uint8 public constant REASON_MERCHANT_BLOCKED = 6;
    uint8 public constant REASON_OVER_MERCHANT_CAP = 7;
    uint8 public constant REASON_OVER_DAILY_CAP = 8;
    uint8 public constant REASON_REPLAY = 9;
    uint8 public constant REASON_INSUFFICIENT_FUNDS = 10;
    uint8 public constant REASON_REPUTATION_UNAVAILABLE = 11;

    // ------------------------------------------------------------------ merchant tiers
    uint8 public constant TIER_UNAVAILABLE = 0; // reputation registry call failed -> fail closed
    uint8 public constant TIER_NEW = 1; // count == 0
    uint8 public constant TIER_TRUSTED = 2; // count > 0 && summaryValue >= 0
    uint8 public constant TIER_BLOCKED = 3; // count > 0 && summaryValue < 0

    uint256 public constant FREEZE_THRESHOLD = 3;
    int128 public constant MAX_RATING = 100; // valueDecimals = 0: +100 good, -100 rogue
    int128 public constant REPORT_VALUE = -100;
    string public constant TAG = "x402";

    // ------------------------------------------------------------------ immutables
    IERC20Minimal public immutable usdc;
    IIdentityRegistry public immutable identity;
    IReputationRegistry public immutable reputation;
    IVaultRegistry public immutable registry;

    // ------------------------------------------------------------------ state
    address public owner;
    address public agent;

    uint256 public perTxCap;
    uint256 public dailyCap;
    uint256 public newMerchantDailyCap;

    bool public paused;
    bool public frozen;
    uint256 public violations;

    uint256 internal _spendDay;
    uint256 internal _spentOnDay;
    mapping(uint256 day => mapping(uint256 merchantId => uint256)) internal _merchantSpent;

    struct Payment {
        bool paid;
        bool rated;
        uint256 merchantId;
    }

    mapping(bytes32 challengeId => Payment) public payments;
    mapping(uint256 merchantId => bool) public hasViolation;
    mapping(uint256 merchantId => bool) public reported;

    // ------------------------------------------------------------------ modifiers
    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

    modifier onlyAgent() {
        if (msg.sender != agent) revert NotAgent();
        _;
    }

    /// For rate()/reportMerchant(): a frozen or paused agent can't touch reputation either.
    modifier whenAgentActive() {
        if (paused) revert VaultPaused();
        if (frozen) revert AgentIsFrozen();
        _;
    }

    /// @dev Deployed by VaultRegistry.createVault(); msg.sender is the registry.
    constructor(
        address owner_,
        address agent_,
        IERC20Minimal usdc_,
        IIdentityRegistry identity_,
        IReputationRegistry reputation_,
        uint256 perTxCap_,
        uint256 dailyCap_,
        uint256 newMerchantDailyCap_
    ) {
        if (owner_ == address(0) || agent_ == address(0)) revert ZeroAddress();
        owner = owner_;
        agent = agent_;
        usdc = usdc_;
        identity = identity_;
        reputation = reputation_;
        registry = IVaultRegistry(msg.sender);
        _setLimits(perTxCap_, dailyCap_, newMerchantDailyCap_);
        emit AgentUpdated(address(0), agent_);
    }

    // ================================================================== agent

    /// @notice Pay an ERC-8004-registered merchant for an x402 challenge.
    /// @return success true if USDC moved; false if a policy check failed (never reverts on policy).
    function pay(uint256 merchantId, address payTo, uint256 amount, bytes32 challengeId)
        external
        onlyAgent
        returns (bool success)
    {
        uint8 reason = _checkPolicy(merchantId, payTo, amount, challengeId);
        if (reason != 0) {
            _recordViolation(merchantId, payTo, amount, reason);
            return false;
        }

        // effects
        uint256 today = _today();
        if (_spendDay != today) {
            _spendDay = today;
            _spentOnDay = 0;
        }
        _spentOnDay += amount;
        _merchantSpent[today][merchantId] += amount;
        payments[challengeId] = Payment({paid: true, rated: false, merchantId: merchantId});

        // interaction (balance pre-checked in _checkPolicy, so this only fails on a broken token)
        _safeTransfer(payTo, amount);
        emit Paid(challengeId, merchantId, payTo, amount);
        return true;
    }

    /// @notice Proof-of-payment feedback: only for a challenge this vault paid, once per challenge.
    function rate(bytes32 challengeId, int128 value) external onlyAgent whenAgentActive {
        Payment storage p = payments[challengeId];
        if (!p.paid) revert NotPaid();
        if (p.rated) revert AlreadyRated();
        if (value > MAX_RATING || value < -MAX_RATING) revert BadValue();
        p.rated = true;
        reputation.giveFeedback(p.merchantId, value, 0, TAG, "delivery", "", "", challengeId);
        emit Rated(challengeId, p.merchantId, value);
    }

    /// @notice Negative feedback (-100) for a merchant that caused a policy violation here. Once per merchant.
    function reportMerchant(uint256 merchantId, uint8 reason) external onlyAgent whenAgentActive {
        if (!hasViolation[merchantId]) revert NoViolation();
        if (reported[merchantId]) revert AlreadyReported();
        reported[merchantId] = true;
        reputation.giveFeedback(
            merchantId, REPORT_VALUE, 0, TAG, "violation", "", "", keccak256(abi.encode(address(this), merchantId, reason))
        );
        emit MerchantReported(merchantId, reason);
    }

    // ================================================================== anyone

    function deposit(uint256 amount) external {
        if (!usdc.transferFrom(msg.sender, address(this), amount)) revert TransferFailed();
        emit Deposited(msg.sender, amount);
    }

    // ================================================================== owner

    function setLimits(uint256 perTxCap_, uint256 dailyCap_, uint256 newMerchantDailyCap_) external onlyOwner {
        _setLimits(perTxCap_, dailyCap_, newMerchantDailyCap_);
    }

    function setAgent(address newAgent) external onlyOwner {
        if (newAgent == address(0)) revert ZeroAddress();
        emit AgentUpdated(agent, newAgent);
        agent = newAgent;
    }

    function pause() external onlyOwner {
        paused = true;
        emit PausedSet(true);
    }

    function unpause() external onlyOwner {
        paused = false;
        emit PausedSet(false);
    }

    function resetViolations() external onlyOwner {
        violations = 0;
        frozen = false;
        emit ViolationsReset();
    }

    function withdraw(address to, uint256 amount) external onlyOwner {
        if (to == address(0)) revert ZeroAddress();
        _safeTransfer(to, amount);
        emit Withdrawn(to, amount);
    }

    // ================================================================== views

    function spentToday() public view returns (uint256) {
        return _spendDay == _today() ? _spentOnDay : 0;
    }

    function merchantSpentToday(uint256 merchantId) public view returns (uint256) {
        return _merchantSpent[_today()][merchantId];
    }

    /// @notice Tier + daily budget for a merchant, from ERC-8004 feedback left by registered vaults only.
    /// summaryValue is an AVERAGE across those vaults' "x402" feedback (verified in the v2.0.0 source).
    function merchantTier(uint256 merchantId) public view returns (uint8 tier, uint256 cap) {
        address[] memory clients = registry.vaults(); // always contains this vault -> never empty
        try reputation.getSummary(merchantId, clients, TAG, "") returns (uint64 count, int128 summaryValue, uint8) {
            if (count == 0) return (TIER_NEW, newMerchantDailyCap);
            if (summaryValue < 0) return (TIER_BLOCKED, 0);
            return (TIER_TRUSTED, dailyCap);
        } catch {
            return (TIER_UNAVAILABLE, 0);
        }
    }

    /// @notice Dry-run of pay()'s checks. 0 = would succeed, otherwise the REASON_* code.
    function checkPayment(uint256 merchantId, address payTo, uint256 amount, bytes32 challengeId)
        external
        view
        returns (uint8)
    {
        return _checkPolicy(merchantId, payTo, amount, challengeId);
    }

    // ================================================================== internal

    /// @dev Checks in the order from CLAUDE.md. Must not revert: external calls are wrapped in try/catch.
    function _checkPolicy(uint256 merchantId, address payTo, uint256 amount, bytes32 challengeId)
        internal
        view
        returns (uint8)
    {
        // 1. paused || frozen, amount == 0
        if (paused) return REASON_PAUSED;
        if (frozen) return REASON_FROZEN;
        if (amount == 0) return REASON_ZERO_AMOUNT;

        // 2. payTo must be the merchant's ERC-8004 agentWallet (unknown ids return address(0))
        if (payTo == address(0)) return REASON_UNREGISTERED_PAYEE;
        try identity.getAgentWallet(merchantId) returns (address wallet) {
            if (wallet != payTo) return REASON_UNREGISTERED_PAYEE;
        } catch {
            return REASON_UNREGISTERED_PAYEE;
        }

        // 3. per-transaction cap
        if (amount > perTxCap) return REASON_OVER_TX_CAP;

        // 4. merchant budget from shared reputation
        (uint8 tier, uint256 cap) = merchantTier(merchantId);
        if (tier == TIER_UNAVAILABLE) return REASON_REPUTATION_UNAVAILABLE;
        if (tier == TIER_BLOCKED) return REASON_MERCHANT_BLOCKED;
        if (merchantSpentToday(merchantId) + amount > cap) return REASON_OVER_MERCHANT_CAP;

        // 5. vault-wide daily cap
        if (spentToday() + amount > dailyCap) return REASON_OVER_DAILY_CAP;

        // 6. replay
        if (payments[challengeId].paid) return REASON_REPLAY;

        // funds (checked last so the transfer below can't fail on balance)
        if (usdc.balanceOf(address(this)) < amount) return REASON_INSUFFICIENT_FUNDS;

        return 0;
    }

    function _recordViolation(uint256 merchantId, address payTo, uint256 amount, uint8 reason) internal {
        violations += 1;
        // Only reasons the merchant can cause make it reportable (inflated quote, injected payee, blocked).
        if (
            reason == REASON_UNREGISTERED_PAYEE || reason == REASON_OVER_TX_CAP || reason == REASON_OVER_MERCHANT_CAP
                || reason == REASON_MERCHANT_BLOCKED
        ) {
            hasViolation[merchantId] = true;
        }
        emit PolicyViolation(agent, merchantId, payTo, amount, reason);
        if (!frozen && violations >= FREEZE_THRESHOLD) {
            frozen = true;
            emit AgentFrozen(agent, violations);
        }
    }

    function _setLimits(uint256 perTxCap_, uint256 dailyCap_, uint256 newMerchantDailyCap_) internal {
        if (perTxCap_ > dailyCap_ || newMerchantDailyCap_ > dailyCap_) revert BadLimits();
        perTxCap = perTxCap_;
        dailyCap = dailyCap_;
        newMerchantDailyCap = newMerchantDailyCap_;
        emit LimitsUpdated(perTxCap_, dailyCap_, newMerchantDailyCap_);
    }

    function _safeTransfer(address to, uint256 amount) internal {
        (bool ok, bytes memory data) = address(usdc).call(abi.encodeCall(IERC20Minimal.transfer, (to, amount)));
        if (!ok || (data.length != 0 && !abi.decode(data, (bool)))) revert TransferFailed();
    }

    function _today() internal view returns (uint256) {
        return block.timestamp / 1 days;
    }
}
