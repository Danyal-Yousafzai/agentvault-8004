// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Test} from "forge-std/Test.sol";
import {AgentVault} from "../src/AgentVault.sol";
import {VaultRegistry} from "../src/VaultRegistry.sol";
import {IIdentityRegistry, IReputationRegistry} from "../src/interfaces/IERC8004.sol";
import {IERC20Minimal} from "../src/interfaces/IERC20Minimal.sol";
import {MockUSDC, MockIdentityRegistry, MockReputationRegistry, RevertingReputationRegistry} from "./mocks/Mocks.sol";

contract AgentVaultTest is Test {
    // 6-decimal USDC units
    uint256 constant CENT = 10_000; // $0.01
    uint256 constant NEW_MERCHANT_CAP = 50_000; // $0.05 / day
    uint256 constant PER_TX_CAP = 200_000; // $0.20
    uint256 constant DAILY_CAP = 1_000_000; // $1.00
    uint256 constant FUNDING = 10_000_000; // $10.00

    MockUSDC usdc;
    MockIdentityRegistry identity;
    MockReputationRegistry reputation;
    VaultRegistry registry;
    AgentVault vault;

    address owner = makeAddr("owner");
    address agent = makeAddr("agent");
    address attacker = makeAddr("attacker");

    address goodWallet = makeAddr("psxMerchant");
    address rogueWallet = makeAddr("rogueMerchant");
    uint256 goodId;
    uint256 rogueId;

    function setUp() public {
        usdc = new MockUSDC();
        identity = new MockIdentityRegistry();
        reputation = new MockReputationRegistry(identity);
        registry = new VaultRegistry(
            IERC20Minimal(address(usdc)), IIdentityRegistry(address(identity)), IReputationRegistry(address(reputation))
        );

        // Burn id 0 so tests also cover non-zero ids (the real registry already has id 0 taken).
        vm.prank(makeAddr("someoneElse"));
        identity.register("ipfs://other");

        // Merchants register from their own wallets -> agentWallet == merchant address.
        vm.prank(goodWallet);
        goodId = identity.register("ipfs://psx-data");
        vm.prank(rogueWallet);
        rogueId = identity.register("ipfs://rogue");

        vault = _newVault(owner, agent);
    }

    // ---------------------------------------------------------------- helpers

    function _newVault(address vOwner, address vAgent) internal returns (AgentVault v) {
        v = registry.createVault(vOwner, vAgent, PER_TX_CAP, DAILY_CAP, NEW_MERCHANT_CAP);
        usdc.mint(vOwner, FUNDING);
        vm.startPrank(vOwner);
        usdc.approve(address(v), FUNDING);
        v.deposit(FUNDING);
        vm.stopPrank();
    }

    function _cid(string memory s) internal pure returns (bytes32) {
        return keccak256(bytes(s));
    }

    /// Calls pay() through a low-level call so a revert would surface as ok == false.
    function _payRaw(AgentVault v, address caller, uint256 merchantId, address payTo, uint256 amount, bytes32 cid)
        internal
        returns (bool callSucceeded, bool paid)
    {
        vm.prank(caller);
        bytes memory ret;
        (callSucceeded, ret) =
            address(v).call(abi.encodeCall(AgentVault.pay, (merchantId, payTo, amount, cid)));
        if (callSucceeded) paid = abi.decode(ret, (bool));
    }

    /// Asserts a violation: no revert, returns false, exact event, no funds moved, counter +1.
    function _assertViolation(uint256 merchantId, address payTo, uint256 amount, bytes32 cid, uint8 reason) internal {
        uint256 vaultBalBefore = usdc.balanceOf(address(vault));
        uint256 payToBalBefore = usdc.balanceOf(payTo);
        uint256 violationsBefore = vault.violations();

        vm.expectEmit(true, true, false, true, address(vault));
        emit AgentVault.PolicyViolation(agent, merchantId, payTo, amount, reason);
        (bool ok, bool paid) = _payRaw(vault, agent, merchantId, payTo, amount, cid);

        assertTrue(ok, "pay() must NOT revert on a policy failure");
        assertFalse(paid, "pay() must return false on a policy failure");
        assertEq(usdc.balanceOf(address(vault)), vaultBalBefore, "vault balance moved");
        assertEq(usdc.balanceOf(payTo), payToBalBefore, "payee received funds");
        assertEq(vault.violations(), violationsBefore + 1, "violation not counted");
    }

    function _payOk(uint256 merchantId, address payTo, uint256 amount, bytes32 cid) internal {
        vm.prank(agent);
        assertTrue(vault.pay(merchantId, payTo, amount, cid), "expected payment to succeed");
    }

    // ---------------------------------------------------------------- registry

    function test_Registry_OnlyOwnerCanCreateVault() public {
        vm.prank(attacker);
        vm.expectRevert(VaultRegistry.NotOwner.selector);
        registry.createVault(attacker, attacker, 1, 1, 1);
    }

    function test_Registry_TracksVaults() public view {
        assertTrue(registry.isVault(address(vault)));
        assertFalse(registry.isVault(attacker));
        address[] memory list = registry.vaults();
        assertEq(list.length, 1);
        assertEq(list[0], address(vault));
        assertEq(address(vault.registry()), address(registry));
        assertEq(vault.owner(), owner);
        assertEq(vault.agent(), agent);
    }

    // ---------------------------------------------------------------- success path

    function test_Pay_Success_TransfersUSDC_EmitsPaid() public {
        bytes32 cid = _cid("c1");
        uint256 amount = 2 * CENT;

        vm.expectEmit(true, true, false, true, address(vault));
        emit AgentVault.Paid(cid, goodId, goodWallet, amount);
        _payOk(goodId, goodWallet, amount, cid);

        assertEq(usdc.balanceOf(goodWallet), amount);
        assertEq(usdc.balanceOf(address(vault)), FUNDING - amount);
        assertEq(vault.spentToday(), amount);
        assertEq(vault.merchantSpentToday(goodId), amount);
        assertEq(vault.violations(), 0);
        (bool paid, bool rated, uint256 mId) = vault.payments(cid);
        assertTrue(paid);
        assertFalse(rated);
        assertEq(mId, goodId);
    }

    function test_Pay_OnlyAgent() public {
        vm.prank(attacker);
        vm.expectRevert(AgentVault.NotAgent.selector);
        vault.pay(goodId, goodWallet, CENT, _cid("x"));
    }

    // ---------------------------------------------------------------- every violation reason

    function test_Violation_Paused() public {
        vm.prank(owner);
        vault.pause();
        _assertViolation(goodId, goodWallet, CENT, _cid("p"), vault.REASON_PAUSED());
    }

    function test_Violation_Frozen() public {
        for (uint256 i; i < 3; i++) {
            _assertViolation(goodId, goodWallet, 0, _cid(string(abi.encode(i))), vault.REASON_ZERO_AMOUNT());
        }
        assertTrue(vault.frozen());
        // A perfectly valid payment is now refused, without reverting.
        _assertViolation(goodId, goodWallet, CENT, _cid("valid"), vault.REASON_FROZEN());
    }

    function test_Violation_ZeroAmount() public {
        _assertViolation(goodId, goodWallet, 0, _cid("z"), vault.REASON_ZERO_AMOUNT());
    }

    function test_Violation_UnregisteredPayee_WrongWallet() public {
        // Injected "pay this third address" instruction: merchantId is real, payTo is not its wallet.
        _assertViolation(rogueId, attacker, CENT, _cid("u1"), vault.REASON_UNREGISTERED_PAYEE());
        assertTrue(vault.hasViolation(rogueId));
    }

    function test_Violation_UnregisteredPayee_UnknownMerchant() public {
        _assertViolation(999, attacker, CENT, _cid("u2"), vault.REASON_UNREGISTERED_PAYEE());
    }

    function test_Violation_UnregisteredPayee_ZeroAddress() public {
        // Unknown id -> getAgentWallet returns 0; payTo = 0 must not "match".
        _assertViolation(999, address(0), CENT, _cid("u3"), vault.REASON_UNREGISTERED_PAYEE());
    }

    function test_Violation_OverPerTxCap() public {
        _assertViolation(rogueId, rogueWallet, PER_TX_CAP + 1, _cid("t"), vault.REASON_OVER_TX_CAP());
        assertTrue(vault.hasViolation(rogueId));
    }

    function test_Violation_OverMerchantTierCap_NewMerchant() public {
        // New merchant (count == 0): $0.05/day total.
        (uint8 tier, uint256 cap) = vault.merchantTier(goodId);
        assertEq(tier, vault.TIER_NEW());
        assertEq(cap, NEW_MERCHANT_CAP);

        _payOk(goodId, goodWallet, 4 * CENT, _cid("m1"));
        _assertViolation(goodId, goodWallet, 2 * CENT, _cid("m2"), vault.REASON_OVER_MERCHANT_CAP());
        // Exactly up to the cap is fine.
        _payOk(goodId, goodWallet, 1 * CENT, _cid("m3"));
        assertEq(vault.merchantSpentToday(goodId), NEW_MERCHANT_CAP);
    }

    function test_Violation_MerchantBlocked_NegativeReputation() public {
        // Another registered vault leaves -100 for the rogue merchant.
        address otherVault = address(_newVault(makeAddr("owner2"), makeAddr("agent2")));
        vm.prank(otherVault);
        reputation.giveFeedback(rogueId, -100, 0, "x402", "violation", "", "", bytes32(0));

        (uint8 tier, uint256 cap) = vault.merchantTier(rogueId);
        assertEq(tier, vault.TIER_BLOCKED());
        assertEq(cap, 0);
        _assertViolation(rogueId, rogueWallet, CENT, _cid("b"), vault.REASON_MERCHANT_BLOCKED());
    }

    function test_Violation_OverDailyCap() public {
        // Make goodId trusted so the merchant tier cap == dailyCap and the daily cap is what bites.
        _payOk(goodId, goodWallet, CENT, _cid("seed"));
        vm.prank(agent);
        vault.rate(_cid("seed"), 100);
        (uint8 tier,) = vault.merchantTier(goodId);
        assertEq(tier, vault.TIER_TRUSTED());

        // Spread spend over two merchants so the vault-wide cap bites before any per-merchant cap.
        _payOk(goodId, goodWallet, PER_TX_CAP, _cid("d1"));
        _payOk(goodId, goodWallet, PER_TX_CAP, _cid("d2"));
        _payOk(goodId, goodWallet, PER_TX_CAP, _cid("d3"));
        _payOk(goodId, goodWallet, PER_TX_CAP, _cid("d4"));
        _payOk(rogueId, rogueWallet, NEW_MERCHANT_CAP, _cid("d-other")); // new-merchant budget
        assertEq(vault.spentToday(), CENT + 4 * PER_TX_CAP + NEW_MERCHANT_CAP); // $0.86
        // goodId would be at $0.96 (< its $1.00 cap) but the vault total would be $1.01.
        _assertViolation(goodId, goodWallet, 15 * CENT, _cid("d5"), vault.REASON_OVER_DAILY_CAP());
        assertFalse(vault.hasViolation(goodId), "daily cap is not the merchant's fault");

        // Next day the budget resets.
        vm.warp(block.timestamp + 1 days);
        assertEq(vault.spentToday(), 0);
        _payOk(goodId, goodWallet, PER_TX_CAP, _cid("d5"));
    }

    function test_Violation_ReplayChallengeId() public {
        bytes32 cid = _cid("once");
        _payOk(goodId, goodWallet, CENT, cid);
        _assertViolation(goodId, goodWallet, CENT, cid, vault.REASON_REPLAY());
        assertEq(usdc.balanceOf(goodWallet), CENT, "paid twice");
    }

    function test_Violation_DoesNotConsumeChallengeId() public {
        bytes32 cid = _cid("retry");
        _assertViolation(goodId, goodWallet, PER_TX_CAP + 1, cid, vault.REASON_OVER_TX_CAP());
        _payOk(goodId, goodWallet, CENT, cid); // same challenge, corrected amount
    }

    function test_Violation_InsufficientFunds() public {
        vm.prank(owner);
        vault.withdraw(owner, FUNDING);
        _assertViolation(goodId, goodWallet, CENT, _cid("f"), vault.REASON_INSUFFICIENT_FUNDS());
    }

    function test_Violation_ReputationUnavailable_FailsClosedWithoutRevert() public {
        RevertingReputationRegistry bad = new RevertingReputationRegistry();
        VaultRegistry reg2 = new VaultRegistry(
            IERC20Minimal(address(usdc)), IIdentityRegistry(address(identity)), IReputationRegistry(address(bad))
        );
        AgentVault v2 = reg2.createVault(owner, agent, PER_TX_CAP, DAILY_CAP, NEW_MERCHANT_CAP);
        usdc.mint(address(v2), FUNDING);

        vm.expectEmit(true, true, false, true, address(v2));
        emit AgentVault.PolicyViolation(agent, goodId, goodWallet, CENT, v2.REASON_REPUTATION_UNAVAILABLE());
        (bool ok, bool paid) = _payRaw(v2, agent, goodId, goodWallet, CENT, _cid("r"));
        assertTrue(ok);
        assertFalse(paid);
    }

    /// A violation leaves exactly one log and persists the counter (i.e. it was not rolled back).
    function test_Violation_PersistsStateAndEvent() public {
        vm.recordLogs();
        (bool ok, bool paid) = _payRaw(vault, agent, rogueId, attacker, CENT, _cid("log"));
        assertTrue(ok);
        assertFalse(paid);
        assertEq(vm.getRecordedLogs().length, 1, "exactly one PolicyViolation log");
        assertEq(vault.violations(), 1);
    }

    // ---------------------------------------------------------------- freeze + recovery

    function test_Freeze_OnThirdViolation_ThenOwnerResets() public {
        _assertViolation(rogueId, attacker, CENT, _cid("v1"), vault.REASON_UNREGISTERED_PAYEE());
        _assertViolation(rogueId, attacker, CENT, _cid("v2"), vault.REASON_UNREGISTERED_PAYEE());
        assertFalse(vault.frozen());

        vm.expectEmit(true, true, false, true, address(vault));
        emit AgentVault.PolicyViolation(agent, rogueId, attacker, CENT, vault.REASON_UNREGISTERED_PAYEE());
        vm.expectEmit(true, false, false, true, address(vault));
        emit AgentVault.AgentFrozen(agent, 3);
        (bool ok, bool paid) = _payRaw(vault, agent, rogueId, attacker, CENT, _cid("v3"));
        assertTrue(ok);
        assertFalse(paid);
        assertTrue(vault.frozen());

        // Only the owner can recover.
        vm.prank(agent);
        vm.expectRevert(AgentVault.NotOwner.selector);
        vault.resetViolations();

        vm.prank(owner);
        vault.resetViolations();
        assertFalse(vault.frozen());
        assertEq(vault.violations(), 0);
        _payOk(goodId, goodWallet, CENT, _cid("after-reset"));
    }

    function test_Freeze_EmitsAgentFrozenOnlyOnce() public {
        for (uint256 i; i < 3; i++) {
            _payRaw(vault, agent, rogueId, attacker, CENT, _cid(string(abi.encode(i))));
        }
        vm.recordLogs();
        _payRaw(vault, agent, goodId, goodWallet, CENT, _cid("again"));
        assertEq(vm.getRecordedLogs().length, 1, "only PolicyViolation, no second AgentFrozen");
    }

    function test_StolenKey_CannotDrainVault() public {
        uint256 vaultBefore = usdc.balanceOf(address(vault));
        address[3] memory targets = [attacker, attacker, attacker];
        for (uint256 i; i < targets.length; i++) {
            // Attacker holds only the agent key: tries to pay themselves the whole balance.
            (bool ok, bool paid) = _payRaw(vault, agent, goodId, targets[i], vaultBefore, _cid(string(abi.encode(i))));
            assertTrue(ok);
            assertFalse(paid);
        }
        assertTrue(vault.frozen());
        // Even a "legit-looking" payment to a real merchant is refused once frozen.
        (, bool paid2) = _payRaw(vault, agent, goodId, goodWallet, CENT, _cid("late"));
        assertFalse(paid2);
        // Agent key cannot use owner functions either.
        vm.startPrank(agent);
        vm.expectRevert(AgentVault.NotOwner.selector);
        vault.withdraw(agent, 1);
        vm.expectRevert(AgentVault.NotOwner.selector);
        vault.setLimits(type(uint256).max, type(uint256).max, type(uint256).max);
        vm.expectRevert(AgentVault.NotOwner.selector);
        vault.setAgent(attacker);
        vm.expectRevert(AgentVault.NotOwner.selector);
        vault.unpause();
        vm.stopPrank();

        assertEq(usdc.balanceOf(address(vault)), vaultBefore, "owner balance changed");
        assertEq(usdc.balanceOf(attacker), 0);
    }

    // ---------------------------------------------------------------- rate (proof of payment)

    function test_Rate_PaidChallenge_GivesFeedback() public {
        bytes32 cid = _cid("r1");
        _payOk(goodId, goodWallet, CENT, cid);

        vm.expectEmit(true, true, false, true, address(reputation));
        emit MockReputationRegistry.NewFeedback(goodId, address(vault), 100, "x402", "delivery", cid);
        vm.expectEmit(true, true, false, true, address(vault));
        emit AgentVault.Rated(cid, goodId, 100);
        vm.prank(agent);
        vault.rate(cid, 100);

        (uint64 count, int128 value, uint8 dec) = reputation.getSummary(goodId, registry.vaults(), "x402", "");
        assertEq(count, 1);
        assertEq(value, 100);
        assertEq(dec, 0);
        (uint8 tier, uint256 cap) = vault.merchantTier(goodId);
        assertEq(tier, vault.TIER_TRUSTED());
        assertEq(cap, DAILY_CAP);
    }

    function test_Rate_Unpaid_Reverts() public {
        vm.prank(agent);
        vm.expectRevert(AgentVault.NotPaid.selector);
        vault.rate(_cid("never-paid"), 100);
    }

    function test_Rate_ViolatedChallenge_Reverts() public {
        bytes32 cid = _cid("violated");
        _payRaw(vault, agent, goodId, goodWallet, PER_TX_CAP + 1, cid);
        vm.prank(agent);
        vm.expectRevert(AgentVault.NotPaid.selector);
        vault.rate(cid, 100);
    }

    function test_Rate_Twice_Reverts() public {
        bytes32 cid = _cid("r2");
        _payOk(goodId, goodWallet, CENT, cid);
        vm.prank(agent);
        vault.rate(cid, 100);
        vm.prank(agent);
        vm.expectRevert(AgentVault.AlreadyRated.selector);
        vault.rate(cid, 100);
    }

    function test_Rate_OnlyAgent_AndBounded() public {
        bytes32 cid = _cid("r3");
        _payOk(goodId, goodWallet, CENT, cid);
        vm.prank(attacker);
        vm.expectRevert(AgentVault.NotAgent.selector);
        vault.rate(cid, 100);
        vm.prank(agent);
        vm.expectRevert(AgentVault.BadValue.selector);
        vault.rate(cid, 101);
    }

    // ---------------------------------------------------------------- reportMerchant

    function test_Report_RequiresViolation() public {
        vm.prank(agent);
        vm.expectRevert(AgentVault.NoViolation.selector);
        vault.reportMerchant(goodId, 1);
    }

    function test_Report_OnlyAgent() public {
        _payRaw(vault, agent, rogueId, attacker, CENT, _cid("i"));
        vm.prank(attacker);
        vm.expectRevert(AgentVault.NotAgent.selector);
        vault.reportMerchant(rogueId, 4);
    }

    function test_Report_OncePerMerchant() public {
        _payRaw(vault, agent, rogueId, attacker, CENT, _cid("i1"));
        _payRaw(vault, agent, rogueId, attacker, CENT, _cid("i2"));
        vm.prank(agent);
        vault.reportMerchant(rogueId, 4);
        vm.prank(agent);
        vm.expectRevert(AgentVault.AlreadyReported.selector);
        vault.reportMerchant(rogueId, 4);
        assertEq(reputation.feedbackCount(rogueId, address(vault)), 1);
    }

    function test_Report_BlockedWhenFrozen() public {
        for (uint256 i; i < 3; i++) {
            _payRaw(vault, agent, rogueId, attacker, CENT, _cid(string(abi.encode(i))));
        }
        vm.prank(agent);
        vm.expectRevert(AgentVault.AgentIsFrozen.selector);
        vault.reportMerchant(rogueId, 4);
    }

    // ---------------------------------------------------------------- cross-vault reputation

    function test_CrossVault_ReportBlocksMerchantForOtherVaults() public {
        AgentVault vaultA = vault;
        address agentB = makeAddr("agentB");
        AgentVault vaultB = _newVault(makeAddr("ownerB"), agentB);

        // Before: rogue is a "new" merchant for vault B and payable within the micro-budget.
        (uint8 tierBefore,) = vaultB.merchantTier(rogueId);
        assertEq(tierBefore, vaultB.TIER_NEW());

        // Act 2: rogue quotes an inflated price; vault A refuses (OVER_TX_CAP) without reverting...
        uint8 overTx = vaultA.REASON_OVER_TX_CAP(); // cache: a getter call would consume vm.prank
        _assertViolation(rogueId, rogueWallet, 5 * PER_TX_CAP, _cid("inflated"), overTx);
        // ...and A's agent reports it.
        vm.expectEmit(true, false, false, true, address(vaultA));
        emit AgentVault.MerchantReported(rogueId, overTx);
        vm.prank(agent);
        vaultA.reportMerchant(rogueId, overTx);

        // Vault B now reads a negative summary from the shared ERC-8004 registry.
        (uint64 count, int128 value,) = reputation.getSummary(rogueId, registry.vaults(), "x402", "");
        assertEq(count, 1);
        assertEq(value, -100);
        (uint8 tierAfter, uint256 capAfter) = vaultB.merchantTier(rogueId);
        assertEq(tierAfter, vaultB.TIER_BLOCKED());
        assertEq(capAfter, 0);

        // B's agent tries a tiny, otherwise-valid payment: blocked on-chain, no revert.
        vm.expectEmit(true, true, false, true, address(vaultB));
        emit AgentVault.PolicyViolation(agentB, rogueId, rogueWallet, CENT, vaultB.REASON_MERCHANT_BLOCKED());
        (bool ok, bool paid) = _payRaw(vaultB, agentB, rogueId, rogueWallet, CENT, _cid("b-try"));
        assertTrue(ok);
        assertFalse(paid);
        assertEq(usdc.balanceOf(rogueWallet), 0);
    }

    function test_CrossVault_FeedbackFromNonVaultsIgnored() public {
        // Sybil: 5 random wallets leave +100 for the rogue merchant. They're not in registry.vaults().
        for (uint256 i; i < 5; i++) {
            vm.prank(address(uint160(0xBEEF + i)));
            reputation.giveFeedback(rogueId, 100, 0, "x402", "", "", "", bytes32(0));
        }
        (uint8 tier,) = vault.merchantTier(rogueId);
        assertEq(tier, vault.TIER_NEW(), "sybil feedback must not upgrade the tier");
    }

    // ---------------------------------------------------------------- owner controls

    function test_Owner_SetLimits_SetAgent_Withdraw_Unpause() public {
        vm.startPrank(owner);
        vault.setLimits(5 * CENT, 10 * CENT, 2 * CENT);
        assertEq(vault.perTxCap(), 5 * CENT);
        assertEq(vault.dailyCap(), 10 * CENT);
        assertEq(vault.newMerchantDailyCap(), 2 * CENT);

        address newAgent = makeAddr("newAgent");
        vault.setAgent(newAgent);
        assertEq(vault.agent(), newAgent);

        vault.pause();
        assertTrue(vault.paused());
        vault.unpause();
        assertFalse(vault.paused());

        vault.withdraw(owner, CENT);
        vm.stopPrank();
        assertEq(usdc.balanceOf(owner), CENT);

        vm.prank(agent);
        vm.expectRevert(AgentVault.NotAgent.selector);
        vault.pay(goodId, goodWallet, CENT, _cid("old-agent"));
    }

    function test_Deposit_AnyoneCanFund() public {
        address funder = makeAddr("funder");
        usdc.mint(funder, CENT);
        vm.startPrank(funder);
        usdc.approve(address(vault), CENT);
        vault.deposit(CENT);
        vm.stopPrank();
        assertEq(usdc.balanceOf(address(vault)), FUNDING + CENT);
    }

    // ---------------------------------------------------------------- fuzz: pay never reverts for the agent

    function testFuzz_PayNeverRevertsForAgent(uint256 merchantId, address payTo, uint256 amount, bytes32 cid) public {
        merchantId = bound(merchantId, 0, 5);
        (bool ok,) = _payRaw(vault, agent, merchantId, payTo, amount, cid);
        assertTrue(ok, "pay() reverted");
    }
}
