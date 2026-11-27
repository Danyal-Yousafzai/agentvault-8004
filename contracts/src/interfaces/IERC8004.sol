// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/// @notice Subset of the ERC-8004 IdentityRegistry (v2.0.0) we depend on.
/// Verified against github.com/erc-8004/erc-8004-contracts and the live Fuji proxy
/// 0x8004A818BFB912233c491871b3d84c89A494BD9e (getVersion() == "2.0.0").
/// Notes from the source:
///  - agentIds start at 0 (`_lastId++`).
///  - register() sets agentWallet = msg.sender, so merchants register from their own wallet.
///  - getAgentWallet() returns address(0) for unknown ids (it does not revert).
interface IIdentityRegistry {
    function register(string calldata agentURI) external returns (uint256 agentId);
    function getAgentWallet(uint256 agentId) external view returns (address);
    function ownerOf(uint256 agentId) external view returns (address);
    function isAuthorizedOrOwner(address spender, uint256 agentId) external view returns (bool);
}

/// @notice Subset of the ERC-8004 ReputationRegistry (v2.0.0) we depend on.
/// Live Fuji proxy: 0x8004B663056A597Dffe9eCcC1965A193B7388713.
/// Notes from the source:
///  - giveFeedback reverts "Self-feedback not allowed" if msg.sender is the agent's owner/operator,
///    and reverts ERC721NonexistentToken for unknown agentIds.
///  - getSummary reverts "clientAddresses required" on an empty list.
///  - summaryValue is the AVERAGE of matching, non-revoked feedback (WAD-normalised, then scaled
///    to the most common valueDecimals). It is not a sum.
interface IReputationRegistry {
    function giveFeedback(
        uint256 agentId,
        int128 value,
        uint8 valueDecimals,
        string calldata tag1,
        string calldata tag2,
        string calldata endpoint,
        string calldata feedbackURI,
        bytes32 feedbackHash
    ) external;

    function getSummary(uint256 agentId, address[] calldata clientAddresses, string calldata tag1, string calldata tag2)
        external
        view
        returns (uint64 count, int128 summaryValue, uint8 summaryValueDecimals);
}
