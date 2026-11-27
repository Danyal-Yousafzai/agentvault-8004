// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/// @notice 6-decimal USDC stand-in (matches Fuji USDC decimals()).
contract MockUSDC {
    string public constant name = "USD Coin";
    string public constant symbol = "USDC";
    uint8 public constant decimals = 6;

    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;

    event Transfer(address indexed from, address indexed to, uint256 value);
    event Approval(address indexed owner, address indexed spender, uint256 value);

    function mint(address to, uint256 amount) external {
        balanceOf[to] += amount;
        emit Transfer(address(0), to, amount);
    }

    function approve(address spender, uint256 amount) external returns (bool) {
        allowance[msg.sender][spender] = amount;
        emit Approval(msg.sender, spender, amount);
        return true;
    }

    function transfer(address to, uint256 amount) external returns (bool) {
        _move(msg.sender, to, amount);
        return true;
    }

    function transferFrom(address from, address to, uint256 amount) external returns (bool) {
        uint256 a = allowance[from][msg.sender];
        require(a >= amount, "allowance");
        if (a != type(uint256).max) allowance[from][msg.sender] = a - amount;
        _move(from, to, amount);
        return true;
    }

    function _move(address from, address to, uint256 amount) internal {
        require(balanceOf[from] >= amount, "balance");
        balanceOf[from] -= amount;
        balanceOf[to] += amount;
        emit Transfer(from, to, amount);
    }
}

/// @notice Mirrors IdentityRegistryUpgradeable v2.0.0 behaviour that AgentVault relies on.
contract MockIdentityRegistry {
    uint256 internal _lastId; // ids start at 0, like the real registry
    mapping(uint256 => address) internal _owner;
    mapping(uint256 => address) internal _wallet;

    function register(string calldata) external returns (uint256 agentId) {
        agentId = _lastId++;
        _owner[agentId] = msg.sender;
        _wallet[agentId] = msg.sender; // agentWallet defaults to the registering wallet
    }

    function getAgentWallet(uint256 agentId) external view returns (address) {
        return _wallet[agentId]; // address(0) for unknown ids, no revert
    }

    function ownerOf(uint256 agentId) public view returns (address o) {
        o = _owner[agentId];
        require(o != address(0), "ERC721NonexistentToken");
    }

    function isAuthorizedOrOwner(address spender, uint256 agentId) external view returns (bool) {
        return ownerOf(agentId) == spender;
    }
}

/// @notice Mirrors ReputationRegistryUpgradeable v2.0.0 giveFeedback/getSummary semantics:
/// self-feedback ban, revert on empty client list, tag filtering, AVERAGE (not sum).
contract MockReputationRegistry {
    struct Feedback {
        int128 value;
        uint8 valueDecimals;
        string tag1;
        string tag2;
    }

    MockIdentityRegistry public immutable identity;
    mapping(uint256 => mapping(address => Feedback[])) internal _feedback;

    event NewFeedback(
        uint256 indexed agentId, address indexed clientAddress, int128 value, string tag1, string tag2, bytes32 feedbackHash
    );

    constructor(MockIdentityRegistry identity_) {
        identity = identity_;
    }

    function giveFeedback(
        uint256 agentId,
        int128 value,
        uint8 valueDecimals,
        string calldata tag1,
        string calldata tag2,
        string calldata,
        string calldata,
        bytes32 feedbackHash
    ) external {
        require(valueDecimals <= 18, "too many decimals");
        require(!identity.isAuthorizedOrOwner(msg.sender, agentId), "Self-feedback not allowed");
        _feedback[agentId][msg.sender].push(Feedback(value, valueDecimals, tag1, tag2));
        emit NewFeedback(agentId, msg.sender, value, tag1, tag2, feedbackHash);
    }

    function feedbackCount(uint256 agentId, address client) external view returns (uint256) {
        return _feedback[agentId][client].length;
    }

    function getSummary(uint256 agentId, address[] calldata clients, string calldata tag1, string calldata tag2)
        external
        view
        returns (uint64 count, int128 summaryValue, uint8 summaryValueDecimals)
    {
        require(clients.length > 0, "clientAddresses required");
        Acc memory acc;
        acc.t1 = keccak256(bytes(tag1));
        acc.t2 = keccak256(bytes(tag2));
        for (uint256 i; i < clients.length; i++) {
            _accumulate(_feedback[agentId][clients[i]], acc);
        }
        count = acc.count;
        if (count == 0) return (0, 0, 0);
        uint8 mode;
        uint64 max;
        for (uint8 d; d <= 18; d++) {
            if (acc.decimalCounts[d] > max) {
                max = acc.decimalCounts[d];
                mode = d;
            }
        }
        int256 avgWad = acc.sum / int256(uint256(count));
        summaryValue = int128(avgWad / int256(10 ** uint256(18 - mode)));
        summaryValueDecimals = mode;
    }

    struct Acc {
        bytes32 t1;
        bytes32 t2;
        int256 sum;
        uint64 count;
        uint64[19] decimalCounts;
    }

    function _accumulate(Feedback[] storage list, Acc memory acc) internal view {
        bytes32 empty = keccak256("");
        for (uint256 j; j < list.length; j++) {
            Feedback storage fb = list[j];
            if (acc.t1 != empty && acc.t1 != keccak256(bytes(fb.tag1))) continue;
            if (acc.t2 != empty && acc.t2 != keccak256(bytes(fb.tag2))) continue;
            acc.sum += int256(fb.value) * int256(10 ** uint256(18 - fb.valueDecimals));
            acc.decimalCounts[fb.valueDecimals]++;
            acc.count++;
        }
    }
}

/// @notice Reputation registry that always reverts, to prove pay() fails closed without reverting.
contract RevertingReputationRegistry {
    function getSummary(uint256, address[] calldata, string calldata, string calldata)
        external
        pure
        returns (uint64, int128, uint8)
    {
        revert("down");
    }

    function giveFeedback(uint256, int128, uint8, string calldata, string calldata, string calldata, string calldata, bytes32)
        external
        pure
    {
        revert("down");
    }
}
