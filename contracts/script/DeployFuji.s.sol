// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Script, console2} from "forge-std/Script.sol";
import {VmSafe} from "forge-std/Vm.sol";
import {VaultRegistry} from "../src/VaultRegistry.sol";
import {AgentVault} from "../src/AgentVault.sol";
import {IERC20Minimal} from "../src/interfaces/IERC20Minimal.sol";
import {IIdentityRegistry, IReputationRegistry} from "../src/interfaces/IERC8004.sol";

/// @notice Deploys VaultRegistry + two AgentVaults to Avalanche Fuji.
///
/// Run from the REPO ROOT so Foundry picks up ./.env:
///   dry run:   forge script contracts/script/DeployFuji.s.sol --root contracts --rpc-url fuji
///   broadcast: forge script contracts/script/DeployFuji.s.sol --root contracts --rpc-url fuji --broadcast
///
/// On --broadcast only, writes contracts/deployments/fuji.json. A dry run never touches it.
/// scripts/setup_fuji.py merges it into the repo-root deployments.json.
contract DeployFuji is Script {
    uint256 constant CHAIN_ID = 43113;

    address constant USDC = 0x5425890298aed601595a70AB815c96711a31Bc65;
    address constant IDENTITY = 0x8004A818BFB912233c491871b3d84c89A494BD9e;
    address constant REPUTATION = 0x8004B663056A597Dffe9eCcC1965A193B7388713;

    // 6-decimal USDC
    uint256 constant PER_TX_CAP = 50_000; // $0.05
    uint256 constant DAILY_CAP = 200_000; // $0.20
    uint256 constant NEW_MERCHANT_DAILY_CAP = 50_000; // $0.05

    function run() external returns (VaultRegistry registry, AgentVault vaultA, AgentVault vaultB) {
        require(block.chainid == CHAIN_ID, "DeployFuji: not on Avalanche Fuji (43113)");
        require(IDENTITY.code.length > 0 && REPUTATION.code.length > 0, "DeployFuji: ERC-8004 registries missing");
        require(USDC.code.length > 0, "DeployFuji: USDC missing");

        uint256 ownerPk = vm.envUint("OWNER_PRIVATE_KEY");
        address owner = vm.addr(ownerPk);
        address agent = vm.addr(vm.envUint("AGENT_PRIVATE_KEY"));
        require(owner != agent, "DeployFuji: owner and agent must differ");

        console2.log("Deployer / OWNER :", owner);
        console2.log("AGENT            :", agent);
        console2.log("OWNER AVAX (wei) :", owner.balance);

        vm.startBroadcast(ownerPk);
        registry = new VaultRegistry(IERC20Minimal(USDC), IIdentityRegistry(IDENTITY), IReputationRegistry(REPUTATION));
        vaultA = registry.createVault(owner, agent, PER_TX_CAP, DAILY_CAP, NEW_MERCHANT_DAILY_CAP);
        vaultB = registry.createVault(owner, agent, PER_TX_CAP, DAILY_CAP, NEW_MERCHANT_DAILY_CAP);
        vm.stopBroadcast();

        require(registry.owner() == owner, "registry owner mismatch");
        require(registry.isVault(address(vaultA)) && registry.isVault(address(vaultB)), "vaults not registered");
        require(vaultA.owner() == owner && vaultA.agent() == agent, "vaultA roles mismatch");
        require(vaultB.owner() == owner && vaultB.agent() == agent, "vaultB roles mismatch");

        console2.log("");
        console2.log("==================== AgentVault x402 on Fuji ====================");
        console2.log("vaultRegistry :", address(registry));
        console2.log("vaultA        :", address(vaultA));
        console2.log("vaultB        :", address(vaultB));
        console2.log("limits (USDC 6dp): perTx", PER_TX_CAP, "daily", DAILY_CAP);
        console2.log("                   newMerchantDaily", NEW_MERCHANT_DAILY_CAP);
        console2.log("=================================================================");

        if (vm.isContext(VmSafe.ForgeContext.ScriptBroadcast)) {
            _writeDeployments(owner, agent, registry, vaultA, vaultB);
        } else {
            console2.log("Dry run: deployments.json NOT written (addresses above are simulated).");
        }
    }

    function _writeDeployments(
        address owner,
        address agent,
        VaultRegistry registry,
        AgentVault vaultA,
        AgentVault vaultB
    ) internal {
        string memory k = "deployments";
        vm.serializeString(k, "network", "avalanche-fuji");
        vm.serializeUint(k, "chainId", CHAIN_ID);
        vm.serializeUint(k, "deployBlock", block.number);
        vm.serializeAddress(k, "usdc", USDC);
        vm.serializeAddress(k, "identityRegistry", IDENTITY);
        vm.serializeAddress(k, "reputationRegistry", REPUTATION);
        vm.serializeAddress(k, "owner", owner);
        vm.serializeAddress(k, "agent", agent);
        vm.serializeAddress(k, "vaultRegistry", address(registry));
        vm.serializeAddress(k, "vaultA", address(vaultA));
        string memory json = vm.serializeAddress(k, "vaultB", address(vaultB));

        string memory path = "deployments/fuji.json"; // relative to contracts/; merged into ../deployments.json by setup_fuji.py
        vm.writeJson(json, path);
        console2.log("Wrote", path);
    }
}
