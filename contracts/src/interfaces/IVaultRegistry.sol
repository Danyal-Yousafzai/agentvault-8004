// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

interface IVaultRegistry {
    function vaults() external view returns (address[] memory);
    function isVault(address vault) external view returns (bool);
}
