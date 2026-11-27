// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {AgentVault} from "./AgentVault.sol";
import {IERC20Minimal} from "./interfaces/IERC20Minimal.sol";
import {IIdentityRegistry, IReputationRegistry} from "./interfaces/IERC8004.sol";
import {IVaultRegistry} from "./interfaces/IVaultRegistry.sol";

/// @title VaultRegistry
/// @notice Owner-gated factory for AgentVaults. Deploying through createVault() is the ONLY way an address
/// enters the trusted client set, so vaults() (passed to ERC-8004 getSummary) and isVault() (checked by
/// merchants against the Paid event emitter) can't be polluted by self-registered contracts.
contract VaultRegistry is IVaultRegistry {
    error NotOwner();
    error ZeroAddress();

    event VaultCreated(address indexed vault, address indexed vaultOwner, address indexed agent);
    event OwnershipTransferred(address indexed previousOwner, address indexed newOwner);

    IERC20Minimal public immutable usdc;
    IIdentityRegistry public immutable identity;
    IReputationRegistry public immutable reputation;

    address public owner;
    address[] internal _vaults;
    mapping(address => bool) public isVault;

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

    constructor(IERC20Minimal usdc_, IIdentityRegistry identity_, IReputationRegistry reputation_) {
        if (address(usdc_) == address(0) || address(identity_) == address(0) || address(reputation_) == address(0)) {
            revert ZeroAddress();
        }
        usdc = usdc_;
        identity = identity_;
        reputation = reputation_;
        owner = msg.sender;
        emit OwnershipTransferred(address(0), msg.sender);
    }

    /// @notice Deploy a vault for `vaultOwner`, controlled day-to-day by `agent`. Amounts are 6-decimal USDC.
    function createVault(
        address vaultOwner,
        address agent,
        uint256 perTxCap,
        uint256 dailyCap,
        uint256 newMerchantDailyCap
    ) external onlyOwner returns (AgentVault vault) {
        vault = new AgentVault(vaultOwner, agent, usdc, identity, reputation, perTxCap, dailyCap, newMerchantDailyCap);
        _vaults.push(address(vault));
        isVault[address(vault)] = true;
        emit VaultCreated(address(vault), vaultOwner, agent);
    }

    function vaults() external view returns (address[] memory) {
        return _vaults;
    }

    function vaultCount() external view returns (uint256) {
        return _vaults.length;
    }

    function transferOwnership(address newOwner) external onlyOwner {
        if (newOwner == address(0)) revert ZeroAddress();
        emit OwnershipTransferred(owner, newOwner);
        owner = newOwner;
    }
}
