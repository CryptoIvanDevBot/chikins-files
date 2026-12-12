from web3 import Web3
from web3.exceptions import ContractLogicError
from settings import GAME

FLED = Web3.to_hex(Web3.keccak(text="FledTheCoop(uint256,uint32,address,uint96,uint64,bytes32)"))
TRANSFER = Web3.to_hex(Web3.keccak(text="Transfer(address,address,uint256)"))
ZERO = bytes(32)

# Минимальный ABI исходного контракта, типы и порядок аргументов как в Abscan.
def method(name, inputs, outputs, state="view"):
    def args(types):
        return [{"name": f"arg{i}", "type": t} for i, t in enumerate(types)]
    return dict(type="function", name=name, inputs=args(inputs), outputs=args(outputs), stateMutability=state)


ABI = [method("exitCount", [], ["uint32"]), method("exitsOpen", [], ["bool"]),
       method("ownerOf", ["uint256"], ["address"]),
       method("quoteFleeTheCoop", ["uint256", "address"], ["uint256"]),
       method("fleeTheCoop", ["uint256", "address"], ["bytes32"], "payable")]


def first_owned(game, wallet, tokens):
    for token in tokens:
        try:
            if game.functions.ownerOf(token).call() == wallet:
                return token
        except ContractLogicError as exc:
            # Solady ERC721.ownerOf reverts with TokenDoesNotExist().
            if "ceea21b6" not in str(exc).lower() and "ceea21b6" not in str(exc.data).lower():
                raise
    return None
